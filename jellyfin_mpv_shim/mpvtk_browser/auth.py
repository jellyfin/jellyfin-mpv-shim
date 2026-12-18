"""Login, the lock screen, and user switching.

Covers the login form and Quick Connect, the startup-PIN lock gate, user
switching with its PIN prompt, and per-user PIN setup.

State on ``self``: ``_login`` / ``_login_error`` mirror the login form
(the renderer owns the live text; we mirror so Connect can read all three
fields at once), and ``_pin`` / ``_pin_error`` / ``_locked`` drive the lock
gate. Reads ``self.source`` and ``self.server``; leaves the screen via
core's ``navigate`` / ``nav_stack``.
"""

import logging

from ..constants import CONNECT_WRONG_SERVER, REAUTH_WRONG_SERVER
from ..i18n import _, _p
from ..sign_in import TIMED_OUT
from ..mpvtk.widgets import (
    Box,
    Busy,
    Button,
    Checkbox,
    Column,
    Dialog,
    Icon,
    Row,
    Spacer,
    Text,
    TextBox,
    VScroll,
)
from . import theme
from .components import chrome, server_icon
from .settings.servers import changed_server_text

log = logging.getLogger("mpvtk_browser.auth")


class AuthMixin:

    # See components/chrome.py.
    _busy = staticmethod(chrome.busy)


    # kind -> (loader, renderer) method names. Merged into
    # one dispatch table by core's _routes().
    ROUTES = {
        "connecting": (None, "_render_connecting"),
        "locked": (None, "_render_locked"),
        "login": (None, "_render_login"),
    }

    # ------------------------------------------------------------ users

    def _users(self):
        """Local users for the switcher: ``[{id, name, locked, active}]``."""
        if self.controller is None:
            return []
        try:
            return list(self.controller.list_users() or [])
        except Exception:
            log.debug("list_users failed", exc_info=True)
            return []

    def _switch_user(self, user):
        # Re-read by id: every caller hands in a dict from the scene it was
        # drawn in, and a switch changes `active` before that scene is
        # redrawn. Picking the previous profile again in that gap read it as
        # still active and did nothing (e2e test_profiles_live).
        user = next((u for u in self._users()
                     if u.get("id") == user.get("id")), None)
        if user is None or user.get("active"):
            return
        if user.get("locked"):
            self._ask_pin(user)
        else:
            self._do_switch_user(user, None)

    def _ask_pin(self, user):
        state = {"pin": "", "error": None}
        over_lock = self._locked

        def close():
            self._close_dialog(over_lock)

        def build():
            rows = [Text(_("Switch to %s") % user.get("name", ""), size="title",
                         bold=True)]
            if state["error"]:
                rows.append(Text(state["error"], size="small", color=theme.FAV_RED))
            rows += [
                TextBox("switch-pin", placeholder=_("PIN"), mask=True, w=240,
                        on_change=lambda v: state.__setitem__("pin", v),
                        on_submit=lambda v: submit()),
                self._dialog_buttons([
                    Button(_("Cancel"), id="switch-cancel",
                           on_click=close),
                    Button(_("Switch"), id="switch-ok", on_click=submit)]),
            ]
            return Dialog("switchpin", self._dialog_shell("switchpin", rows),
                          on_dismiss=close)

        def submit():
            self._do_switch_user(user, state["pin"], on_bad_pin=lambda: (
                state.__setitem__("error", _("Incorrect PIN.")),
                self._show_dialog(build, over_lock)))
        self._show_dialog(build, over_lock)

    def _do_switch_user(self, user, pin, on_bad_pin=None):
        ep = self._epoch
        # The last switch asked for owns the screen. A superseded one that
        # finishes late -- a slow server's -- would otherwise draw its own
        # outcome (a sign-in form, say), and that navigation moves the
        # epoch, so the newer switch's result is then dropped as stale:
        # signed in as one profile, showing another's form.
        self._switch_gen += 1
        gen = self._switch_gen
        if self._switch_from is None:       # the first of a burst: on screen
            self._switch_from = next((u.get("id") for u in self._users()
                                      if u.get("active")), None)
            self.invalidate()                # Add Server is drawn from it

        def work():
            return self.controller.switch_user(user.get("id"), pin)

        def let_go():
            # `always`, not `done`: a click during a slow switch moves the
            # epoch and drops `done`, and the marker then disabled Add
            # Server and filed later sign-ins under the old profile. Only
            # the newest switch of a burst clears it.
            if gen == self._switch_gen:
                self._switch_from = None

        def done(source):
            if gen != self._switch_gen:
                return
            if source is False:
                if on_bad_pin is not None:
                    on_bad_pin()
                return
            # Whatever was open was the other profile's.
            self._close_dialog()
            self._close_dialog(over_lock=True)
            if source is None:
                # Switched fine, but nothing to browse: no reachable server
                # and nothing downloaded. A profile whose saved server is
                # merely unreachable gets the startup screen's Retry / Sign
                # In rather than a sign-in form that implies its login is
                # gone (Izzie, 2026-09-28); one with no server at all has
                # nothing to retry, so it signs in.
                self._locked = False
                if self._profile_has_servers():
                    self.show_connecting()
                    self.connect_failed()
                else:
                    self.show_login()
                return
            # Also here, not only on the branch above: switching user is the
            # OTHER way off the lock screen, and `_render_locked` offers it
            # precisely so a locked user cannot lock the whole client out.
            # `set_source` stopped clearing the flag (a server connecting must
            # not open the gate), so without this the switch lands back on the
            # lock screen -- and if the new user has no PIN, `verify_pin`
            # answers False for every entry, so nothing can ever unlock it
            # again for the life of the process.
            self._locked = False
            self.set_source(source)
        self.run_async(work, done, ep, always=let_go)

    def _open_pin_setup(self, u):
        # Seeded, not defaulted off: saving a changed PIN used to clear
        # the user's startup requirement without saying so.
        state = {"cur": "", "new": "", "confirm": "",
                 "startup": bool(u.get("require_startup")), "error": None}

        def build():
            rows = [Text(_("Set PIN for %s") % u.get("name", ""), size="title",
                         bold=True)]
            if state["error"]:
                rows.append(Text(state["error"], size="small", color=theme.FAV_RED))
            if u.get("locked"):
                rows.append(self._pin_field(_("Current PIN"), "ps-cur", state,
                                            "cur", on_submit=save))
            rows += [
                self._pin_field(_("New PIN"), "ps-new", state, "new",
                                on_submit=save),
                self._pin_field(_p("form label", "Confirm"), "ps-confirm",
                                state, "confirm",
                                on_submit=save),
                Checkbox(_("Require this PIN at startup"), state["startup"],
                         id="ps-startup",
                         on_toggle=lambda: (state.__setitem__(
                             "startup", not state["startup"]),
                             self._show_dialog(build))),
                Row([
                    Button(_("Remove PIN"), id="ps-remove",
                           on_click=lambda: save(remove=True))
                    if u.get("locked") else Spacer(h=0),
                    Spacer(),
                    Button(_("Cancel"), id="ps-cancel",
                           on_click=self._close_dialog),
                    Button(_("Save"), id="ps-ok", on_click=save),
                ], gap=10, align="center", justify="end"),
            ]
            return Dialog("pinsetup",
                          self._dialog_shell("pinsetup", rows, w=460),
                          on_dismiss=self._close_dialog)

        def save(remove=False):
            if self.controller is None:
                return self._close_dialog()
            if u.get("locked"):
                # Fail CLOSED: an exception here used to fall through and
                # apply the new PIN (or Remove PIN) without the current one
                # ever being confirmed.
                try:
                    ok = self.controller.unlock_user(u.get("id"),
                                                     state["cur"])
                except Exception:
                    log.debug("pin verify failed", exc_info=True)
                    ok = False
                if not ok:
                    state["error"] = _("Current PIN is incorrect.")
                    return self._show_dialog(build)
            if not remove and not state["new"]:
                # Empty new+confirm compared equal and fell through to
                # set_pin(None), i.e. Save on a "Set PIN" dialog quietly
                # removed the lock.
                state["error"] = _("Enter a new PIN.")
                return self._show_dialog(build)
            if not remove and state["new"] != state["confirm"]:
                state["error"] = _("The PINs don't match.")
                return self._show_dialog(build)
            # set_user_pin returns False on failure, and _safe discarded
            # both that and any exception — so the dialog closed and the user
            # was told nothing, believing their account was now locked (or
            # unlocked) when it was not. Report it in the dialog instead.
            try:
                ok = self.controller.set_user_pin(
                    u.get("id"), None if remove else state["new"],
                    require_startup=state["startup"])
            except Exception:
                log.error("set_user_pin failed", exc_info=True)
                ok = False
            if not ok:
                state["error"] = (_("The PIN could not be removed.") if remove
                                  else _("The PIN could not be saved."))
                return self._show_dialog(build)
            self._close_dialog()
            self._after_users_changed()
        self._show_dialog(build)

    @staticmethod
    def _pin_field(label, node_id, state, key, on_submit=None):
        return Row([Text(label, w=140, size="normal", color=theme.SUBTLE_FG),
                    TextBox(node_id, placeholder=label, mask=True, w=200,
                            on_change=lambda v: state.__setitem__(key, v),
                            on_submit=(None if on_submit is None
                                       else lambda v: on_submit()))],
                   gap=10, align="center")

    # --------------------------------------------------------------- login

    def show_login(self, reauth=None):
        """Show the add-server / login screen.

        Only resets the nav stack when there is nowhere to go back *to*: with
        servers already connected this is "add another", and cancelling has
        to return you to the library rather than trapping you on the form.

        ``reauth`` is a saved server whose token the server no longer accepts
        -- ``{"uuid", "name", "address", "username"}``. The same form, because
        it is the same three fields and the same two ways to fill them, but
        the login is sent as a **replacement** for that server rather than as
        a new one: see ``ClientManager.reauthenticate`` for why the identity
        has to survive. Without this the only way back into a signed-out
        server was to remove it and add it again, which silently orphaned
        every download made from it.
        """
        route = {"kind": "login",
                 "title": _("Sign In Again") if reauth else _("Add Server")}
        if reauth:
            route["_reauth"] = dict(reauth)
            # Seeded here, on the navigation, rather than in the builder: a
            # builder runs on every repaint and would overwrite whatever the
            # user was halfway through typing (docs/browser-shell.md 3).
            self._login["server"] = reauth.get("address") or ""
            self._login["user"] = reauth.get("username") or ""
            self._login["pass"] = ""
            self._login_error = None
        else:
            # A fresh form on every arrival. The last sign-in's server, user
            # and password stayed here across a profile switch, and one
            # Connect then signed the new profile in AS the previous person
            # (B8). Profiles are people (docs/offline-sync.md section 1).
            self._login = {"server": "", "user": "", "pass": ""}
            self._login_error = None
        # Cleared on every arrival, not accumulated: a stale list from the
        # last time this screen was open would offer addresses that may no
        # longer be there, and the scan below is a second away.
        self._discovered = []
        if self.server is None and not reauth:
            self.navigate(route, reset=True)
        else:
            self.navigate(route)
        # Not while re-authenticating: every row here fills in a DIFFERENT
        # server's address, which is the one edit that turns that form back
        # into "add a server" without saying so -- the same reason the known
        # servers block is hidden there.
        if not reauth:
            self._scan_for_servers()

    def _render_login(self, route, size):
        # One sign-in at a time (sign_in.py). While one is in progress this
        # form shows it, also when it was left and opened again: nothing can
        # be typed or started, and Cancel ends it.
        pending = self._pending_sign_in()

        def field(fid, ph, key, mask=False):
            if pending is not None:
                typed = {"server": pending.server,
                         "user": pending.username}.get(key) or ""
                return Row([
                    Text(ph, w=140, size="normal", color=theme.SUBTLE_FG),
                    Text(typed, w=360, size="normal",
                         color=theme.SUBTLE_FG),
                ], gap=12, align="center")
            return Row([
                Text(ph, w=140, size="normal", color=theme.SUBTLE_FG),
                # Enter submits from any field. Typing a password and
                # pressing Enter is the reflex on every login form there
                # is, and here it did nothing at all.
                TextBox(fid, text=self._login[key], placeholder=ph, mask=mask,
                        w=360,
                        on_change=lambda v, k=key: self._login.__setitem__(
                            k, v),
                        on_submit=lambda v: self._do_login()),
            ], gap=12, align="center")

        attempt = route.get("_attempt")
        over = attempt.reason if attempt is not None else None
        # Over for a reason its worker does not know yet: it is still in a
        # network call.
        qc = route.get("_qc") if over is None else None
        reauth = route.get("_reauth")
        if reauth:
            rows = [
                Text(_("Sign In Again"), size="hero", bold=True),
                # Named, because this form is reachable for two different
                # servers and the fields are pre-filled either way -- a user
                # who cannot see which one they are signing into has to
                # guess whose password to type.
                Text(_("Your saved login for %s is no longer accepted. "
                       "Signing in again keeps its downloads and settings.")
                     % (reauth.get("name") or reauth.get("address") or ""),
                     size="small", color=theme.SUBTLE_FG, wrap=True, w=460),
            ]
        else:
            rows = [Text(_("Connect to Jellyfin"), size="hero", bold=True)]
        error = self._login_error
        if pending is not None and not qc:
            error = _("Connecting…")
        elif over == TIMED_OUT:
            error = _("The server took too long to answer.")
        elif route.get("_refused") and self.controller.sign_in_busy():
            # Asked at each build, so it goes when the next one can start.
            error = _("Another sign-in is still in progress.")
        if error:
            rows.append(Text(error, size="small", color=theme.FAV_RED))

        known = []
        # Not offered while re-authenticating: every entry fills in a
        # *different* server's address, which is the one edit that turns this
        # form back into "add a server" without saying so.
        if self.controller is not None and not qc and not reauth:
            try:
                known = self.controller.known_servers() or []
            except Exception:
                known = []
        # Both server lists go in ONE scrolling box above the form (see
        # _server_box), so the fields and Connect stay put at any count.
        servers = []
        # Above the saved list, because this is the block that answers "what
        # is my server's address" for somebody who has never typed one.
        if not qc and not reauth:
            servers += self._discovered_rows(route, pending is not None)
        if known:
            servers.append(Text(_("Previously added servers"), size="small",
                                color=theme.SUBTLE_FG))
            for i, k in enumerate(known):
                addr = k.get("address", "")
                servers.append(Row([
                    # These are addresses, not connections -- nothing has
                    # been tried yet -- so the glyph says only where each
                    # one is.
                    Icon(server_icon(k), 16, color=theme.SUBTLE_FG),
                    Text(k.get("name") or addr, size="normal", flex=1),
                    Button(_("Use"), id="login-known-%d" % i, size="small",
                           disabled=pending is not None,
                           on_click=lambda a=addr: self._use_known_server(a)),
                    # Straight into Quick Connect for THIS server. "Use"
                    # only filled the URL box, so the actual passwordless
                    # path still meant finding the button below and
                    # starting over — on the one screen where the point is
                    # not to type anything.
                    Button(_("Quick Connect"), id="login-known-qc-%d" % i,
                           size="small", icon="phonelink_lock",
                           disabled=pending is not None,
                           on_click=lambda a=addr: self._quick_connect_to(
                               route, a)),
                ], id="login-known-row-%d" % i, pad=8, gap=10, radius=6,
                   align="center", bg=theme.PANEL_BG))

        rest = []
        if qc:
            # Quick Connect: the user types this code into any signed-in
            # Jellyfin client; we poll until the server authorizes it.
            rest += [
                Text(_("Quick Connect"), size="large", bold=True),
                Text(_("Enter this code in the Jellyfin app or web client:"),
                     size="small", color=theme.SUBTLE_FG, wrap=True, w=460),
                Text(qc.get("code") or _("Requesting…"), size=44, bold=True,
                     align="center"),
                Text(qc.get("status") or "", size="small",
                     color=theme.SUBTLE_FG, align="center"),
                self._dialog_buttons([
                    Button(_("Cancel"), id="login-qc-cancel",
                           on_click=lambda: self._cancel_quick_connect(route)),
                ]),
            ]
        else:
            rest += [
                field("login-server", _("Server URL"), "server"),
                field("login-user", _("Username"), "user"),
                field("login-pass", _("Password"), "pass", mask=True),
                Row([
                    # jellyfin-web's own Quick Connect icon. It was a radio
                    # receiver, which reads as broadcast only if you already
                    # knew what the button did.
                    Button(_("Use Quick Connect"), id="login-qc",
                           icon="phonelink_lock",
                           disabled=pending is not None,
                           on_click=lambda: self._start_quick_connect(route)),
                    Spacer(),
                    # Ends the sign-in first, and leaves the form on the next
                    # press. With none running it is only offered when there
                    # is something to go back to; on a first run there is no
                    # library behind this screen.
                    Button(_("Cancel"), id="login-cancel",
                           on_click=(self.go_back if pending is None else
                                     lambda: self._cancel_sign_in(pending)))
                    if pending is not None or len(self.nav_stack) > 1
                    else Spacer(h=0),
                    Button(_("Sign In") if reauth else _("Connect"),
                           id="login-connect",
                           disabled=pending is not None,
                           on_click=self._do_login),
                ], gap=10, align="center"),
            ]

        if servers:
            rows.append(self._server_box(servers, rows + rest, size))
        form = Column(rows + rest, pad=self.LOGIN_PAD, gap=self.LOGIN_GAP,
                      bg=theme.CARD_BG, radius=12, border=theme.BORDER,
                      w=self.LOGIN_W, align="stretch")
        return Box([Spacer(),
                    Row([Spacer(), form, Spacer()]),
                    Spacer()],
                   flex=1, direction="column", align="stretch", gap=10)

    LOGIN_W = 560
    LOGIN_PAD = 28
    LOGIN_GAP = 16

    def _server_box(self, servers, others, size):
        """The saved and discovered servers, scrolling on their own.

        Both lists used to sit in the form directly, above the fields, so
        each server pushed Server URL and Connect further down. At 1280x720,
        three of each was enough to put Connect below the window. This box is
        as tall as its rows when they fit and capped at whatever the window
        leaves after the rest of the form when they do not, so the form
        looks the same with a few servers and stays usable with eighty.
        """
        from ..mpvtk.layout import measure_h

        inner_w = self.LOGIN_W - 2 * self.LOGIN_PAD
        body = Column(servers, gap=self.LOGIN_GAP, align="stretch")
        natural = measure_h(body, inner_w)
        spent = measure_h(
            Column(others, pad=self.LOGIN_PAD, gap=self.LOGIN_GAP,
                   w=self.LOGIN_W, align="stretch"), self.LOGIN_W)
        # The inserted box costs one more gap in the form; 24 keeps the card
        # off the window's edges. The floor keeps a couple of rows visible on
        # a window too short for the form either way.
        room = size[1] - spent - self.LOGIN_GAP - 2 * 24
        cap = max(120, room)
        if natural <= cap:
            return body
        return VScroll(body, id="login-servers", h=cap)

    def _scan_for_servers(self):
        """Look for servers on this network, in the background.

        A second of broadcast on the loop thread would freeze the form for a
        second, and the answer is worth nothing if the user cannot type while
        it arrives.

        Nothing is selected and nothing is signed into: the replies are not
        authenticated -- anything on the network can answer with any name and
        any address -- so this offers addresses and the user chooses one.
        """
        if self.controller is None:
            return
        scan = getattr(self.controller, "discover_servers", None)
        if scan is None:
            return
        ep = self._epoch

        def done(found):
            self._discovered = list(found or [])
            if self._discovered:
                self.invalidate()

        self.run_async(lambda: scan(), done, ep)

    def _discovered_rows(self, route, locked=False):
        """The "Servers on your network" block, or [] when nothing answered.

        **The address is shown, not only the name.** A discovery reply is
        unauthenticated, so the name is whatever the answering machine chose
        to call itself and the address is the only part a user can judge --
        see the apiclient's `discovery` module, which says the same thing to
        its own callers.
        """
        found = [s for s in (self._discovered or []) if s.get("Address")]
        if not found:
            return []
        rows = [Text(_("Servers on your network"), size="small",
                     color=theme.SUBTLE_FG)]
        for i, server in enumerate(found):
            address = server.get("Address") or ""
            name = server.get("Name") or address
            rows.append(Row([
                Icon("lan", 16, color=theme.SUBTLE_FG),
                # Two lines rather than one: the name is the thing you
                # recognise and the address is the thing you check, and at
                # 460px one line of "Name -- http://10.0.0.5:8096" ellipsizes
                # away exactly the half that is evidence.
                Column([
                    Text(name, size="normal"),
                    Text(address, size="small", color=theme.SUBTLE_FG),
                ], gap=2, flex=1),
                Button(_("Use"), id="login-found-%d" % i, size="small",
                       disabled=locked,
                       on_click=lambda a=address: self._use_known_server(a)),
            ], id="login-found-row-%d" % i, pad=8, gap=10, radius=6,
               align="center", bg=theme.PANEL_BG))
        return rows

    def _use_known_server(self, address):
        self._login["server"] = address
        self.invalidate()

    def _quick_connect_to(self, route, address):
        """Fill the URL and start Quick Connect against it in one step."""
        self._login["server"] = address
        self._start_quick_connect(route)

    def _start_quick_connect(self, route):
        server = (self._login.get("server") or "").strip()
        if not server:
            self._login_error = _("Enter the server URL first.")
            self.invalidate()
            return
        if self.controller is None:
            return
        reauth = route.get("_reauth")
        # A Quick Connect waiting for its approval holds nothing up, and the
        # next sign-in replaces it: `waiting`.
        attempt = self._begin_sign_in(route, server=server, waiting=True)
        if attempt is None:
            return
        # THIS attempt's state. Every closure below reads it, never
        # route["_qc"]: a Quick Connect cancelled and started again puts a
        # new dict there, and the first attempt's poller read the second's
        # "not cancelled" and kept going -- approving the cancelled code
        # signed in, and its outcome cleared the code on screen.
        qc = route["_qc"] = {"code": None, "attempt": attempt,
                             "status": _("Contacting the server…")}
        self.invalidate()

        def on_code(code):
            if attempt.reason is None:
                qc["code"] = code
                qc["status"] = _("Waiting for approval…")
                self.invalidate()

        def work():
            if reauth:
                return self.controller.reauthenticate_quick_connect(
                    reauth["uuid"], on_code, attempt, address=server)
            return self.controller.quick_connect(server, on_code,
                                                 attempt), None

        def over():
            if route.get("_qc") is qc:
                route.pop("_qc", None)

        self._run_sign_in(attempt, work,
                          _("Quick Connect was not approved."), over)

    def _cancel_quick_connect(self, route):
        qc = route.pop("_qc", None)
        if qc is not None:
            self._cancel_sign_in(qc["attempt"])

    # ------------------------------------------------ one sign-in at a time

    def _pending_sign_in(self):
        """The sign-in in progress anywhere in the app, or None."""
        if self.controller is None:
            return None
        try:
            return self.controller.pending_sign_in()
        except Exception:
            log.debug("pending_sign_in failed", exc_info=True)
            return None

    def _begin_sign_in(self, route, **kw):
        """Take the slot for this form, or say that another one has it."""
        attempt = self.controller.begin_sign_in(owner_id=self._switch_from,
                                                **kw)
        route.pop("_qc", None)      # one that timed out is still there
        self._login_error = None
        route["_refused"] = attempt is None
        if attempt is None:
            route.pop("_attempt", None)     # its timeout would be shown
            self.invalidate()
            return None
        route["_attempt"] = attempt
        return attempt

    def _cancel_sign_in(self, attempt):
        self.controller.cancel_sign_in(attempt)
        self._login_error = None
        self.invalidate()

    def _run_sign_in(self, attempt, work, failed, over=lambda: None):
        """Run one sign-in and land on the login it wrote.

        ``work()`` returns ``(uuid or False, reason)``. An attempt that was
        given up on reports nothing here: the form says why by itself, and
        may have been used for another one since.

        Not gated on the epoch, which also moves when the library refreshes
        under the form: any server reconnecting does that. What counts is
        whether this form is still there, and still about this attempt: one
        that was written frees the slot and then connects, and the next can
        be typed and started meanwhile."""
        form = self.route

        def done(result):
            uuid, reason = result
            if attempt.reason is not None:
                return
            mine = form.get("_attempt") is attempt and next(
                (r for r in reversed(self.nav_stack)
                 if r.get("kind") == "login"), None) is form
            if mine:
                over()
                self._login_error = (
                    None if uuid else self._login_failure(reason, failed))
                if uuid:
                    # A password outlives nothing it was typed for (B8).
                    self._login["pass"] = ""
            if not uuid:
                return
            if mine and self.route is form:
                self._after_login(uuid)
            elif not self._offline_chosen:
                # The form was left, or is about another one. The login is
                # saved all the same, and would be missing until something
                # reconnects.
                source = self.controller.rebuild_source()
                if source is not None:
                    self.set_source(source, server_uuid=self.server,
                                    keep_place=True)

        self.run_async(work, done, None)

    @staticmethod
    def _login_failure(reason, fallback):
        """The error line under the form.

        Only a reason the user would act on differently earns its own
        string. A wrong address is that: the generic line asks them to check
        their details, and someone whose password is right retypes it
        instead of looking at the field that is actually wrong.
        """
        if reason == REAUTH_WRONG_SERVER:
            return _("That address is a different server. To sign in to it, "
                     "add it as a new server instead.")
        return fallback

    def _do_login(self):
        if self.controller is None or self._pending_sign_in() is not None:
            return
        info = dict(self._login)
        route = self.route or {}
        reauth = route.get("_reauth")
        attempt = self._begin_sign_in(route, server=info["server"],
                                      username=info["user"])
        if attempt is None:
            return
        # Still true after the slot is free, while the new login connects.
        self._login_error = _("Connecting…")
        self.invalidate()

        def work():
            if reauth:
                return self.controller.reauthenticate(
                    reauth["uuid"], info["user"], info["pass"],
                    address=info["server"], attempt=attempt)
            # The re-auth shape, so `_run_sign_in` has one case and not two.
            return self.controller.add_server(
                info["server"], info["user"], info["pass"], attempt), None

        self._run_sign_in(
            attempt, work,
            _("Could not sign in. Please check your details.") if reauth else
            _("Could not connect. Please check your details."))

    def _after_login(self, landing):
        """Land on the login that was just written, not the last one browsed.

        `set_source` with no uuid asks `_pick_server`, whose fallback is
        `get_last_server()` -- right for a reconnect and wrong here, because
        signing in to a server IS a request to look at it. ``landing`` is
        what the sign-in said it wrote, which is not always what the form
        asked for: another person signing in there gets a login of their own.
        A login filed under another profile is not in the source, and then
        the fallback is right.
        """
        source = None
        if self.controller is not None:
            try:
                source = self.controller.rebuild_source()
            except Exception:
                log.warning("rebuild_source failed", exc_info=True)
        if source is None:
            return
        self.set_source(source, server_uuid=landing)

    # -------------------------------------------------------------- locked

    def show_locked(self):
        """Show the startup-PIN unlock gate.

        Idempotent: re-locking an already-locked UI must not wipe a PIN the
        user is halfway through typing (the tray can fire show/hide at any
        moment)."""
        if self._locked:
            return
        self._locked = True
        self._lock_dialog = None
        # Plays and opens things, and is not worth keeping.
        self._menu = None
        self._pin["pin"] = ""
        self._pin_error = None
        self.navigate({"kind": "locked", "title": _("Locked")}, reset=True)

    def maybe_relock(self):
        """Re-gate the UI behind the startup PIN when the window is released
        or re-surfaced. Unlocking once must not leave the client open for the
        rest of the process's life — closing to the tray and re-raising
        re-prompts, matching the Tk browser."""
        if self.controller is None:
            return
        try:
            if self.controller.needs_unlock():
                self.show_locked()
        except Exception:
            log.debug("relock check failed", exc_info=True)

    def show_connecting(self):
        """Come up on the connecting screen while the network settles.

        The browser used to open straight onto an empty home route, which
        rendered as a bare ``_busy()`` spinner: no explanation, and — with a
        server that never answers — no way out short of killing the app.
        Tk had this screen; mpvtk had the route name in ``CHROME_FREE`` and
        nothing behind it."""
        self.navigate({"kind": "connecting"}, reset=True)

    def _render_connecting(self, route, size):
        rows = [
            Text(_("Connecting to your server…"), size="page", bold=True),
            Spacer(h=8),
            Row([Spacer(), Busy(), Spacer()]),
        ]
        if route.get("_connect_error"):
            rows.append(Spacer(h=8))
            rows.append(Text(route["_connect_error"], size="small",
                             color=theme.FAV_RED, wrap=True, w=416))

        # The escape hatch, and the reason this screen exists: with a server
        # that is down or slow, everything already on disk is still
        # playable. Only offered when there is something to browse — an
        # empty offline library is a worse dead end than the spinner.
        actions = []
        if self._have_downloads():
            actions.append(Button(_("Work Offline"), id="conn-offline",
                                  icon="file_download",
                                  on_click=self._work_offline))
        if route.get("_connect_error"):
            # Only once the connect has actually given up: a Retry offered
            # while the first attempt is still in flight just starts a
            # second one racing the first.
            actions.append(Button(_("Retry"), id="conn-retry", icon="refresh",
                                  on_click=self._retry_connect))
            if route.get("_connect_anyway"):
                actions.append(Button(_("Try Anyway"), id="conn-anyway",
                                      on_click=self._connect_anyway))
            actions.append(Button(_("Sign In"), id="conn-login", icon="person",
                                  on_click=self.show_login))
        if actions:
            rows.append(Spacer(h=14))
            # Four do not fit the card in one row.
            step = 3 if len(actions) <= 3 else 2
            for i in range(0, len(actions), step):
                rows.append(Row([Spacer()] + actions[i:i + step] + [Spacer()],
                                gap=10))
        card = Column(rows, pad=32, gap=8, bg=theme.CARD_BG, radius=12,
                      border=theme.BORDER, w=480, align="stretch")
        return Box([Spacer(), Row([Spacer(), card, Spacer()]), Spacer()],
                   flex=1, direction="column", align="stretch")

    def _profile_has_servers(self):
        """Has the ACTIVE profile a saved login? Not `known_servers`, which
        answers for every local profile (it is there so a new one need not
        retype an address): a profile would be offered Retry on servers it
        never signed in to."""
        if self.controller is None:
            return False
        try:
            return bool(self.controller.list_servers())
        except Exception:
            log.debug("list_servers failed", exc_info=True)
            return False

    def _have_downloads(self):
        if self.controller is None:
            return False
        try:
            return bool(self.controller.has_downloads())
        except Exception:
            log.debug("has_downloads failed", exc_info=True)
            return False

    def _work_offline(self):
        """Give up on the connect and browse the catalog instead.

        Does not touch the ``work_offline`` *setting* — this is a one-shot
        escape from a slow startup, not a preference change. If the connect
        lands later, set_source swaps the live source in over the top."""
        if self.controller is None:
            return
        ep = self._epoch

        def work():
            return self.controller.offline_source()

        def done(source):
            if source is None:
                # has_downloads said yes and the source came back empty:
                # nothing to browse, so stay put rather than dead-ending on
                # an empty library.
                self.set_status(_("There is nothing downloaded to browse."))
                self.invalidate()
                return
            self.set_source(source)

        self.run_async(work, done, ep)

    def connect_failed(self, message=None):
        """The startup connect gave up. Called from the connect thread."""
        if self.route.get("kind") != "connecting":
            return
        # A server that is there but is another one now: say that, and offer
        # it (owner, 2026-12-13).
        changed = next((s for s in self._servers_snapshot()
                        if s.get("problem") == CONNECT_WRONG_SERVER), None)
        self.route["_connect_anyway"] = (
            (changed["uuid"], changed["other_id"])
            if changed and changed.get("other_id") else None)
        self.route["_connect_error"] = (
            changed_server_text(changed) if changed
            else message or _("Couldn't reach your saved server(s)."))
        self.invalidate()

    def _connect_anyway(self):
        asked = self.route.pop("_connect_anyway", None)
        if asked is None:
            return
        self.route.pop("_connect_error", None)
        uuid, other_id = asked
        self.reconnect_server(uuid, anyway=other_id,
                              on_refused=self.connect_failed)

    def _render_locked(self, route, size):
        """Startup PIN gate.

        A full page rather than a modal, and it offers the other local users
        — a locked user must not be able to lock the whole client out, which
        is what a bare PIN prompt with no way past it amounts to."""
        users = [u for u in self._users() if not u.get("active")]
        active = next((u.get("name") for u in self._users()
                       if u.get("active")), None)
        rows = [
            Text(_("Enter your PIN"), size="hero", bold=True),
            Text(_("%s is locked.") % active if active else "",
                 size="normal", color=theme.SUBTLE_FG),
        ]
        if self._pin_error:
            rows.append(Text(self._pin_error, size="small", color=theme.FAV_RED))
        rows += [
            TextBox("lock-pin", text="", placeholder=_("PIN"), mask=True,
                    w=260, on_change=lambda v: self._pin.__setitem__("pin", v),
                    on_submit=lambda v: self._do_unlock()),
            Row([Button(_("Unlock"), id="lock-unlock", icon="lock",
                        on_click=self._do_unlock)], gap=10, justify="end"),
        ]
        if users:
            rows.append(Spacer(h=6))
            rows.append(Text(_("Or switch to another user"), size="small",
                             color=theme.SUBTLE_FG))
            for i, u in enumerate(users):
                rows.append(Row([
                    Icon("lock" if u.get("locked") else "person", 18),
                    Text(u.get("name", "?"), size="normal", flex=1),
                    Button(_("Switch"), id="lock-switch-%d" % i, size="small",
                           on_click=lambda u=u: self._switch_user(u)),
                ], id="lock-user-%d" % i, pad=8, gap=10, radius=6,
                   align="center", bg=theme.PANEL_BG,
                   hover={"fill": theme.BUTTON_BG}))
        form = Column(rows, pad=28, gap=14, bg=theme.CARD_BG, radius=12,
                      border=theme.BORDER, w=460, align="stretch")
        return Box([Spacer(), Row([Spacer(), form, Spacer()]), Spacer()],
                   flex=1, direction="column", align="stretch")

    def _do_unlock(self):
        if self.controller is None:
            return
        pin = self._pin.get("pin", "")
        ep = self._epoch

        def work():
            # False means the PIN was wrong; None means it was right but
            # nothing could be built (no server answered and nothing is
            # downloaded). Conflating the two reported a correct PIN as
            # incorrect — permanently so with work_offline on, since the
            # connect is skipped and there is never a live source.
            if not self.controller.unlock(pin):
                return False
            return self.controller.connect_and_rebuild()

        def done(source):
            if source is False:
                self._pin_error = _("Incorrect PIN.")
                return
            self._pin_error = None
            self._pin["pin"] = ""
            if source is None:
                # Correct PIN, but nothing could be built. If there ARE saved
                # servers this is a failed connect, not a missing account —
                # the connecting screen says so and offers Retry / Work
                # Offline. Dropping straight to the login form (which is what
                # happened) told a user with a temporarily-down server to
                # sign in again, and lost the offline library.
                self._locked = False
                # This profile's own logins, not every profile's: Retry on a
                # profile with none only ever says it still cannot reach one
                # (Izzie, 2026-09-28).
                if self._profile_has_servers():
                    self.show_connecting()
                    self.connect_failed()
                else:
                    self.show_login()
                return
            # Here, not in set_source: answering the PIN is what unlocks, and
            # set_source is also reached by a server connecting or the health
            # check reconnecting -- which used to clear the gate on its own.
            # Before set_source, because navigation is refused while the flag
            # is up and set_source lands on a route.
            self._locked = False
            self.set_source(source)
        self.run_async(work, done, ep)

