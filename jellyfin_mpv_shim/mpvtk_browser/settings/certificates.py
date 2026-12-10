"""The Certificates dialog: a server's own CA and client certificate.

Opened from a server row in Settings > Servers, and from the sign-in form
for the address being typed (a server that wants a client certificate
cannot be added without one). The files are read, checked against the
server, and only kept if the server can be reached with them -- see
certificates.install. They are used for that server only.

Files are chosen with Browse… (the desktop's open-file window, see
file_picker) or typed / pasted where there is none; quotes around a
pasted Windows path are fine.

Save can come back with a step before anything is kept, shown in this
same dialog (mpvtk shows one dialog at a time):

* a password, asked for one file at a time and by its name, only when
  the file has one -- "wrong password" says so and asks again;
* a question, when one file holds both a CA and a client certificate:
  trust the CA in a client certificate file, or use the client
  certificate in a CA file.
"""

import logging
import os

from ...i18n import _
from ...mpvtk.widgets import Button, Column, Dialog, Row, Text, TextBox
from .. import theme

log = logging.getLogger("mpvtk_browser.settings")

DIALOG_W = 540
FIELD_W = DIALOG_W - 2 * 24
BROWSE_W = 110

#: Questions certificates.install can ask (TRUST_CONTAINED_CA,
#: USE_CONTAINED_CLIENT there).
_TRUST_CA = "trust_contained_ca"
_USE_CLIENT = "use_contained_client"


def _describe(cert):
    """One line for an installed certificate: subject and expiry date."""
    if not cert:
        return ""
    subject = cert.get("subject") or ""
    # "CN=me,O=Home" -> "me": the common name is what people recognise.
    for part in subject.split(","):
        if part.strip().upper().startswith("CN="):
            subject = part.strip()[3:]
            break
    expires = (cert.get("not_after") or "")[:10]
    if not expires:
        return subject
    # Named, so a translation can put the date first (docs/i18n.md).
    return (_("%(name)s (expires %(date)s)")
            % {"name": subject, "date": expires})


#: For each question: the field of the file it is about, and the field its
#: other half goes in when the answer is yes.
_FIELDS = {_TRUST_CA: ("client", "ca"), _USE_CLIENT: ("ca", "client")}


def _question_text(ask):
    """(message, detail, no, yes) for a question from install."""
    name = ask.get("file_name") or ""
    subjects = ask.get("subjects") or []
    if ask.get("question") == _TRUST_CA:
        if len(subjects) == 1:
            text = (_("%(file)s also contains the CA certificate %(names)s. "
                      "Trust it for this server?")
                    % {"file": name, "names": subjects[0]})
        else:
            text = (_("%(file)s also contains the CA certificates "
                      "%(names)s. Trust them for this server?")
                    % {"file": name, "names": ", ".join(subjects)})
        detail = _("Only needed when this CA also issued the server's "
                   "certificate. The client certificate works without it.")
        return text, detail, _("Don't trust"), _("Trust")
    text = (_("%(file)s also contains the client certificate %(name)s. "
              "Use it for this server?")
            % {"file": name, "name": subjects[0] if subjects else ""})
    return text, None, _("Don't use"), _("Use")


class CertificatesDialogMixin:

    def open_certificates(self, address, name=None, on_saved=None):
        """Show the dialog for ``address``. ``on_saved`` runs after a
        change was kept, so the caller can reconnect with the new files."""
        if self.controller is None:
            return
        address = self.controller.normalize_server_address(address)
        if not address:
            self._message(_("Type the server address first."),
                          title=_("Certificates"))
            return
        try:
            can_pick = bool(self.controller.can_pick_files())
        except Exception:
            can_pick = False
        state = {
            "ca": "", "client": "",
            # Per file, asked for when needed; never shown in the form.
            "ca_password": None, "client_password": None,
            # Answers to the one-file questions; None is "not asked yet".
            _TRUST_CA: None, _USE_CLIENT: None,
            # None (the form), "password" or "question"; ``ask`` is what
            # install came back with.
            "step": None, "ask": None, "typed_password": "",
            "error": None, "busy": False, "info": None,
            "force": set(), "last_dir": None,
        }

        def refresh():
            try:
                state["info"] = self.controller.certificate_summary(address)
            except Exception:
                log.debug("certificate summary failed", exc_info=True)
                state["info"] = {"https": True, "ca": [], "client": None}

        refresh()

        def set_path(key, value):
            if state[key] == value:
                return
            state[key] = value
            # A new file: its password and the answers about it are stale.
            if key in ("ca", "client"):
                state[key + "_password"] = None
            state[_TRUST_CA] = state[_USE_CLIENT] = None

        def path_field(fid, key, placeholder, title):
            force = key in state["force"]
            box = TextBox(fid, text=state[key], placeholder=placeholder,
                          w=FIELD_W - (BROWSE_W + 8 if can_pick else 0),
                          force=force,
                          on_change=lambda v, k=key: set_path(k, v),
                          on_submit=lambda v: save())
            if not can_pick:
                return box
            return Row([box, Button(
                _("Browse…"), id=fid + "-browse", size="small",
                w=BROWSE_W, disabled=state["busy"],
                on_click=lambda k=key, t=title: browse(k, t))],
                gap=8, align="center")

        def installed(label, text, remove_id, on_remove):
            cells = [Column([
                Text(label, size="small", bold=True),
                Text(text or _("None"), size="caption",
                     color=theme.SUBTLE_FG, wrap=True, w=FIELD_W - 110),
            ], gap=2, flex=1)]
            if text:
                cells.append(Button(_("Remove"), id=remove_id, icon="delete",
                                    size="small", on_click=on_remove,
                                    disabled=state["busy"]))
            return Row(cells, gap=8, align="center")

        def shell(children):
            return Dialog("certs", self._dialog_shell(
                "certs", children, w=DIALOG_W),
                on_dismiss=self._close_dialog)

        def status_line(children):
            from ..components import chrome
            if state["busy"]:
                children.append(Text(_("Checking the connection…"),
                                     size="small", color=theme.SUBTLE_FG))
            elif state["error"]:
                children.append(chrome.paragraph(state["error"], 14, FIELD_W,
                                                 color=theme.FAV_RED))

        def build_password(head):
            from ..components import chrome
            ask = state["ask"] or {}
            name = ask.get("file_name") or ""
            text = (_("Wrong password for %s. Try again.") % name
                    if ask.get("wrong_password")
                    else _("Enter the password for %s.") % name)
            children = head + [
                chrome.paragraph(text, 16, FIELD_W, color=theme.SUBTLE_FG),
                # Forced once after a wrong password, so the box the user
                # types into again is empty and not the box's own copy of
                # the old text.
                TextBox("certs-pass", text=state["typed_password"],
                        placeholder=_("Password"), mask=True, w=FIELD_W,
                        force="pass" in state["force"],
                        on_change=lambda v: state.__setitem__(
                            "typed_password", v),
                        # Enter hands over the box's text; it may be newer
                        # than the last on_change.
                        on_submit=lambda v: (state.__setitem__(
                            "typed_password", v), submit_password())),
            ]
            state["force"].discard("pass")
            status_line(children)
            children.append(self._dialog_buttons([
                Button(_("Cancel"), id="certs-pass-cancel", on_click=back),
                Button(_("OK"), id="certs-pass-ok", on_click=submit_password,
                       disabled=state["busy"]),
            ]))
            return shell(children)

        def build_question(head):
            from ..components import chrome
            text, detail, no, yes = _question_text(state["ask"] or {})
            children = head + [chrome.paragraph(text, 16, FIELD_W)]
            if detail:
                children.append(chrome.paragraph(detail, 14, FIELD_W,
                                                 color=theme.SUBTLE_FG))
            status_line(children)
            children.append(self._dialog_buttons([
                Button(no, id="certs-q-no", on_click=lambda: answer(False),
                       disabled=state["busy"]),
                Button(yes, id="certs-q-yes", on_click=lambda: answer(True),
                       disabled=state["busy"]),
            ]))
            return shell(children)

        def build():
            from ..components import chrome

            info = state["info"] or {}
            title = Text(_("Certificates"), size="title", bold=True)
            where = chrome.paragraph(name or address, 14, FIELD_W,
                                     color=theme.SUBTLE_FG)
            if not info.get("https"):
                return shell([
                    title, where,
                    chrome.paragraph(
                        _("Certificates can only be used with an https "
                          "address."), 16, FIELD_W, color=theme.SUBTLE_FG),
                    self._dialog_buttons([
                        Button(_("Close"), id="certs-close",
                               on_click=self._close_dialog)]),
                ])
            if state["step"] == "password":
                return build_password([title, where])
            if state["step"] == "question":
                return build_question([title, where])

            ca_text = "; ".join(_describe(c) for c in info.get("ca") or [])
            client_text = _describe(info.get("client"))
            children = [
                title, where,
                chrome.paragraph(
                    _("Only used for this server. Add a CA certificate if "
                      "the server uses a private CA, and a client "
                      "certificate if it asks for one. One .p12 file can "
                      "hold both."),
                    14, FIELD_W, color=theme.SUBTLE_FG),
                installed(_("CA certificate"), ca_text, "certs-rm-ca",
                          lambda: remove(ca=True)),
                installed(_("Client certificate"), client_text,
                          "certs-rm-client", lambda: remove(client=True)),
                Text(_("Add or replace"), size="small", bold=True),
                path_field("certs-ca", "ca",
                           _("CA certificate file (.pem, .crt, .der, .p12)"),
                           _("Choose the CA certificate")),
                path_field("certs-client", "client",
                           _("Client certificate with its key (.p12, .pfx "
                             "or .pem)"),
                           _("Choose the client certificate")),
            ]
            # A pushed path is forced into its box once; after that the
            # box is the user's again.
            state["force"].clear()
            status_line(children)
            children.append(self._dialog_buttons([
                Button(_("Close"), id="certs-close",
                       on_click=self._close_dialog),
                Button(_("Save"), id="certs-save", icon="lock",
                       on_click=save, disabled=state["busy"]),
            ]))
            return shell(children)

        def browse(key, title):
            if state["busy"]:
                return
            start = state["last_dir"]

            def work():
                return self.controller.pick_certificate_file(title, start)

            def done(path):
                if not path:
                    return
                set_path(key, path)
                state["force"].add(key)
                state["last_dir"] = os.path.dirname(path)
                state["error"] = None
                self.invalidate()
                # Read it now: a password is asked for right after the
                # file is chosen, not at Save.
                open_picked(key, path)

            def failed(_exc):
                state["error"] = _("The file window could not be opened. "
                                   "Type the path instead.")
                self.invalidate()

            self.run_async(work, done, self._epoch, on_error=failed)

        def open_picked(key, path, password=None):
            """Read a picked file, with ``password`` if one was typed for
            it; ask for one when it needs it."""
            state["busy"] = True
            self.invalidate()

            def work():
                return self.controller.open_certificate_file(
                    key, path, password, address)

            def done(result):
                state["busy"] = False
                if state[key] != path:
                    # Another file was chosen meanwhile; this one is moot.
                    self.invalidate()
                    return
                other = "ca" if key == "client" else "client"
                ask_now = (result.get("ok")
                           and result.get("question") in _FIELDS
                           and not state[other].strip())
                if ask_now:
                    # The file holds the other half too, and its field is
                    # empty: ask now what to do with it.
                    state[key + "_password"] = password or None
                    state.update(step="question", error=None,
                                 ask=dict(result, then="open", path=path))
                elif result.get("ok"):
                    state[key + "_password"] = password or None
                    state.update(step=None, ask=None, error=None)
                elif result.get("needs_password"):
                    state[key + "_password"] = None
                    # "then": what the typed password goes to -- this file,
                    # not a Save.
                    state.update(step="password", error=None,
                                 typed_password="",
                                 ask=dict(result, password_for=key,
                                          then="open", path=path))
                    state["force"].add("pass")
                else:
                    state.update(step=None, ask=None)
                    state["error"] = result.get("message") or _(
                        "The file could not be read.")
                self.invalidate()

            def failed(_exc):
                state["busy"] = False
                state["error"] = _("The file could not be read.")
                self.invalidate()

            def always():
                # Past the epoch `done` does not run; this does, so Browse
                # and Save are never left disabled (as in save below).
                state["busy"] = False
                self.invalidate()

            self.run_async(work, done, self._epoch, on_error=failed,
                           always=always)

        def back():
            state.update(step=None, ask=None, typed_password="", error=None)
            self.invalidate()

        def submit_password():
            ask = state["ask"] or {}
            which = ask.get("password_for")
            if state["busy"] or which not in ("ca", "client"):
                return
            typed = state["typed_password"]
            state["typed_password"] = ""
            if ask.get("then") == "open":
                open_picked(which, ask.get("path"), typed)
                return
            state[which + "_password"] = typed
            save()

        def answer(yes):
            ask = state["ask"] or {}
            question = ask.get("question")
            if state["busy"] or question not in _FIELDS:
                return
            source, other = _FIELDS[question]
            state[question] = yes
            path = ask.get("path") or state[source]
            if yes and path.strip():
                # The other field shows the same file: the form says what
                # will be saved, and the same file in both is used for both.
                state[other] = path
                state[other + "_password"] = state[source + "_password"]
                state["force"].add(other)
            if ask.get("then") == "open":
                state.update(step=None, ask=None)
                self.invalidate()
                return
            save()

        def remove(ca=False, client=False):
            if state["busy"]:
                return
            ok = self.controller.remove_certificates(address, ca=ca,
                                                     client=client)
            if not ok:
                state["error"] = _("The certificate could not be removed.")
            else:
                state["error"] = None
                refresh()
                if on_saved is not None:
                    on_saved()
            self.invalidate()

        def save():
            if state["busy"]:
                return
            if not (state["ca"].strip() or state["client"].strip()):
                # Nothing new to add (removing is done with Remove): there
                # is nothing to save, which is not an error.
                state["error"] = None
                self._close_dialog()
                return
            state["busy"] = True
            state["error"] = None
            self.invalidate()
            args = {
                "ca_path": state["ca"], "client_path": state["client"],
                "ca_password": state["ca_password"],
                "client_password": state["client_password"],
                _TRUST_CA: state[_TRUST_CA], _USE_CLIENT: state[_USE_CLIENT],
            }

            def work():
                return self.controller.install_certificates(address, **args)

            def done(result):
                state["busy"] = False
                if result.get("ok"):
                    # A password outlives nothing it was typed for.
                    state.update(ca="", client="", ca_password=None,
                                 client_password=None, step=None, ask=None)
                    self._close_dialog()
                    self.set_status(_("Certificates saved."))
                    if on_saved is not None:
                        on_saved()
                    return
                if result.get("needs_password") and result.get(
                        "password_for") in ("ca", "client"):
                    # The wrong one is dropped, so it is not tried again.
                    state[result["password_for"] + "_password"] = None
                    state.update(step="password", ask=result, error=None,
                                 typed_password="")
                    state["force"].add("pass")
                elif result.get("question") in (_TRUST_CA, _USE_CLIENT):
                    state.update(step="question", ask=result, error=None)
                else:
                    # Back to the form, where the files can be changed. The
                    # answers are dropped too: Save asks again, so a "No"
                    # that led here can become a "Yes".
                    state.update(step=None, ask=None)
                    state[_TRUST_CA] = state[_USE_CLIENT] = None
                    state["error"] = result.get("message") or _(
                        "The certificates could not be saved.")
                self.invalidate()

            def failed(_exc):
                state["error"] = _("The certificates could not be saved.")

            def always():
                # Past the epoch (the user navigated meanwhile) `done` does
                # not run; this does, so Save is never left disabled.
                state["busy"] = False
                self.invalidate()

            self.run_async(work, done, self._epoch, on_error=failed,
                           always=always)

        self._show_dialog(build)
