"""Slice S4, `reconnect_remote`: remote control, and getting it back.

Critical-path inventory rows 7 and 57. No e2e test issued a remote Play
before this (the inventory's grep); the integration tests of the landing
use fakes. Here the SERVER sends the command -- the test asks it to, as a
phone would -- and the app's own websocket carries it.

- row 7: Play onto an idle app, and onto one already playing: the right
  item, at the offset asked, and not skipped a moment later by the old
  item's stale finish;
- row 57: the network goes, the health check drops the server, the
  network comes back -- and a remote Play reaches the app with no
  restart. That chain (health check -> reconnect -> websocket
  re-registration -> command delivered) "was fully broken before".
"""

import json
import os
import sys
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _accounts  # noqa: E402
import _app  # noqa: E402
import _e2e  # noqa: E402
import _flows  # noqa: E402
import _relay  # noqa: E402
from test_playback_lifecycle import (  # noqa: E402
    LONG_NAME, SECOND_LONG_NAME, _PlaybackCase)

TICKS = 10_000_000


class _RemoteCase(_PlaybackCase):

    def device_id(self):
        with open(os.path.join(self.app.config_dir, "conf.json"),
                  encoding="utf-8") as fh:
            return json.load(fh)["client_uuid"]

    def app_session(self, timeout=30):
        """The app's session on the server: what a phone's cast list
        shows, and what a remote command is addressed to."""
        device = self.device_id()
        found = {}

        def look():
            for s in self.session.api.sessions() or []:
                if s.get("DeviceId") == device and s.get(
                        "SupportsRemoteControl"):
                    found["id"] = s["Id"]
                    return True
            return False
        self.assertTrue(_e2e.wait_for(look, timeout=timeout),
                        "the app has no remote-controllable session")
        return found["id"]

    def remote_play(self, item_id, at_seconds):
        self.session.api.remote_play_media(
            self.app_session(), [item_id],
            params={"startPositionTicks": int(at_seconds * TICKS)})

    def playing(self, item_id):
        return item_id in (self.app.prop("path") or "")

    def assert_lands(self, item_id, at_seconds, what):
        self.assertTrue(_e2e.wait_for(
            lambda: self.playing(item_id)
            and (self.time_pos() or 0) > at_seconds - 5, timeout=45),
            "%s: never playing %s near %d s (path %r, at %r)"
            % (what, item_id, at_seconds, self.app.prop("path"),
               self.time_pos()))
        self.assertLess(abs(self.time_pos() - at_seconds), 15,
                        "%s: started at %.0f s, asked for %d s"
                        % (what, self.time_pos(), at_seconds))
        # Not skipped a moment later by the previous item's finish.
        time.sleep(10)
        self.assertTrue(self.playing(item_id),
                        "%s: the cast item was replaced within 10 s (path "
                        "%r)" % (what, self.app.prop("path")))


class RemotePlayTest(_RemoteCase):
    """Row 7."""

    def test_onto_an_idle_app(self):
        film = self.movie(LONG_NAME)
        self.fresh(film)
        self.remote_play(film, 120)
        self.assert_lands(film, 120, "idle")
        self.assertEqual(0, self.app.quit(timeout=30))

    def test_onto_an_app_already_playing(self):
        first, second = self.movie(LONG_NAME), self.movie(SECOND_LONG_NAME)
        self.fresh(first, second)
        from test_input_live import _InputCase
        _InputCase.open_film(self)
        self.play()
        self.assertTrue(_e2e.wait_for(lambda: self.playing(first)
                                      and self.time_pos() > 2, timeout=30))
        # The cast lands as the first film ENDS: its finish is what could
        # skip the new item (FinishedCallbackTest's cast-at-EOF case, which
        # only a fake had driven). Setup seek, not the claim.
        end = self.app.prop("duration")
        self.app.mpv.command("seek", str(end - 3), "absolute")
        self.remote_play(second, 90)
        self.assert_lands(second, 90, "already playing")
        self.assertEqual(0, self.app.quit(timeout=30))


class TheComicPageStaysTest(_RemoteCase):
    """A comic opened right after a film, or under a cast, keeps its page.
    The second "stopped" comes up to 5 s late, so this watches for 6."""

    def page(self):
        return "page" in str(self.app.prop("path"))

    def assert_stays(self, what):
        self.assertTrue(_e2e.wait_for(self.page, timeout=10),
                        "%s: no page" % what)
        gone = _e2e.wait_for(lambda: not self.page(), timeout=6)
        self.assertFalse(gone, "%s: the page went away" % what)
        self.assertTrue(self.app.prop("keepaspect"), "%s: stretched" % what)

    def play_and_stop(self, item):
        self.session.api.remote_play_media(self.app_session(), [item])
        self.assertTrue(_e2e.wait_for(lambda: self.playing(item)
                                      and self.time_pos() > 1, timeout=30))
        self.session.api.remote_stop(self.app_session())
        self.assertTrue(_e2e.wait_for(lambda: not self.playing(item),
                                      timeout=15))

    def test_after_and_under_what_is_played(self):
        name = "A Test Comic 001"
        comic = [i for i in self.session.find_all(library="Books")
                 if i.get("Name") == name][0]["Id"]
        film = self.movie(LONG_NAME)
        song = self.session.find_all(item_type="Audio")[0]["Id"]
        self.fresh(comic)
        self.fresh(film)
        self.play_and_stop(film)
        _flows.open_by_search(self.app, name, comic, section="Books",
                              landed="bk-read")
        self.app.move_to("bk-read")
        self.app.key("ENTER")
        self.app.wait_for(lambda f: _app.shown(f, "cm-page"), timeout=30,
                          what="the comic reader")
        self.assert_stays("after a film")
        self.play_and_stop(film)
        self.assert_stays("a film over it")
        self.play_and_stop(song)
        self.assert_stays("a song over it")
        self.app.key("ESC")
        self.assertTrue(_e2e.wait_for(lambda: not self.page(), timeout=10),
                        "the page stayed behind the library")
        self.assertEqual(0, self.app.quit(timeout=30))


class RemoteControlComesBackTest(_RemoteCase):
    """Row 57: cut past the health check, restore, and a remote Play
    lands -- no restart. health_check_interval seeded short (as S1's
    scenario 8); the log is the witness that the drop really happened."""

    CONF = {"health_check_interval": 4}

    def log(self):
        try:
            with open(self.app.log_path, encoding="utf-8",
                      errors="replace") as fh:
                return fh.read()
        except OSError:
            return ""

    def test_remote_play_after_the_server_comes_back(self):
        film = self.movie(LONG_NAME)
        self.fresh(film)
        self.app_session()                       # registered, before
        connects = self.log().count("WebSocket connected")
        self.relay.cut()
        self.assertTrue(self.relay.probe_refused())
        self.assertTrue(_e2e.wait_for(
            lambda: "treating as disconnected" in self.log(), timeout=90),
            "no health check dropped the server while it was gone")
        self.relay.restore()
        self.assertTrue(_e2e.wait_for(
            lambda: self.log().count("WebSocket connected") > connects,
            timeout=120), "the websocket never came back")
        # A phone sending Play as soon as the app shows up again. Resent if
        # the first lands in the moment before capabilities are posted --
        # the claim is "without a restart", not "on the first message".
        deadline = time.monotonic() + 90
        while time.monotonic() < deadline and not self.playing(film):
            self.remote_play(film, 60)
            _e2e.wait_for(lambda: self.playing(film), timeout=15)
        self.assert_lands(film, 60, "after the outage")
        self.assertEqual(0, self.app.quit(timeout=30))


class _SignedOutCase(_RemoteCase):
    """The server stops accepting the saved login (the admin removes the
    app's device, which revokes its token) and the health check notices."""

    CONF = {"health_check_interval": 4}
    # Revoking the device would revoke the light tier's shared sign-in for
    # every later test in the leg: it has the same device id.
    FRESH_LOGIN = True

    def credentials(self):
        with open(os.path.join(self.app.config_dir, "users.json"),
                  encoding="utf-8") as fh:
            users = json.load(fh)
        active = next(u for u in users["users"]
                      if u["id"] == users["active"])
        return active["credentials"]

    def credential(self):
        return self.credentials()[0]

    def sign_out_from_the_server(self):
        device = self.device_id()
        admin = _e2e.Session(_accounts.ADMIN_ACCOUNT)
        self.addCleanup(admin.stop)
        admin._request("/Devices?id=%s" % device, "DELETE")
        _flows.open_settings_tab(self.app, "servers")
        self.app.wait_for(lambda f: _app.shown(f, "sv-reauth-0"), timeout=90,
                          what="Sign In Again on the server's row")

    def open_the_form(self):
        self.app.move_to("sv-reauth-0")
        f = self.app.press_until("ENTER",
                                 lambda f: _app.shown(f, "login-pass"),
                                 what="the Sign In Again form")
        # What each box shows: the renderer's own text once a box has been
        # touched, the scene's before that (it makes a field's state only
        # when the field is edited).
        typed = _app.fields(f)
        return {i: typed.get(i, (_app.node(f, i) or {}).get("text"))
                for i in ("login-server", "login-user", "login-pass")}


class SignInAgainTest(_SignedOutCase):
    """The re-authentication walk (Codex rev-3 #10: the inventory said it
    had no UI; auth.py has one). The same server, the same identity -- so
    its downloads and settings survive -- and a new token."""

    def test_the_walk_keeps_the_server(self):
        before = self.credential()
        self.sign_out_from_the_server()
        fields = self.open_the_form()
        self.assertEqual(self.relay.address, fields.get("login-server"))
        self.assertEqual("qa-user", fields.get("login-user"))
        self.assertFalse(fields.get("login-pass"),
                         "the form came back holding a password")
        self.app.type_into("login-pass", _accounts.password_for(
            "qa-user", _e2e.SERVER), masked=True)
        self.app.key("ENTER")
        self.app.wait_for(lambda f: not _app.shown(f, "login-pass")
                          and _app.shown(f, "nav-settings"), timeout=60,
                          what="the library after signing in again")
        # The whole list: re-adding would keep the old entry at [0] and
        # append a second under a fresh uuid (the orphaning this exists for).
        after = self.credentials()
        self.assertEqual([before["uuid"]], [c["uuid"] for c in after],
                         "signing in again did not replace the server in "
                         "place")
        self.assertNotEqual(before["AccessToken"], after[0]["AccessToken"])
        self.remote_play(self.movie(LONG_NAME), 30)
        self.assert_lands(self.movie(LONG_NAME), 30, "after signing in again")
        self.assertEqual(0, self.app.quit(timeout=30))


class TheWrongServerNeverSeesThePasswordTest(_SignedOutCase):
    """Row 49 by request order (Codex rev-3 #10: a final error cannot say
    WHEN the password went). Signing in again to a different server's
    address is refused -- and that server's relay never saw a login."""

    def test_refused_before_the_password(self):
        other = os.environ.get("JMS_E2E_OTHER_SERVER",
                               "http://127.0.0.1:8097")
        host, _, port = other.split("//", 1)[1].partition(":")
        if not _e2e.wait_for(lambda: _e2e_reachable(other), timeout=5):
            self.skipTest("no second server at %s" % other)
        wrong = _relay.Relay((host, int(port or 80)))
        self.addCleanup(wrong.close)
        before = self.credential()
        self.sign_out_from_the_server()
        self.open_the_form()
        self.app.clear_field("login-server")
        self.app.type_into("login-server", wrong.address)
        self.app.type_into("login-pass", _accounts.password_for(
            "qa-user", _e2e.SERVER), masked=True)
        self.app.key("ENTER")
        # Refused: the form stays, saying so.
        time.sleep(5)
        self.assertTrue(_app.shown(self.app.frame(), "login-pass"),
                        "a different server was accepted as this one")
        sent = [path for _m, path in wrong.requests
                if "authenticatebyname" in path.lower()]
        self.assertEqual([], sent, "the password went to the wrong server")
        self.assertTrue(wrong.requests,
                        "the other server was never asked anything, so "
                        "this proves nothing")
        self.assertEqual(before["uuid"], self.credential()["uuid"])
        self.assertEqual(0, self.app.quit(timeout=30))


class TwoServersOneStalledTest(_RemoteCase):
    """Row 57's other half, and row 49's "land on ITS home": a second
    server added from Settings opens on its own Home; then the first one's
    network hangs (a stall -- requests that never answer, worse than a
    refusal) and the second stays responsive: every key moves focus inside
    a second, and a library opens."""

    CONF = {"health_check_interval": 4}

    def search_round_trip(self, term, timeout=30):
        """A fresh search: its results can only come from the server (an
        open library is cached, stale-while-revalidate, and was measured
        coming back with every server hung)."""
        def results(f):
            return {n["id"] for n in (f or {}).get("nodes", [])
                    if (n.get("id") or "").startswith("search-Movies-")}
        # The last search's results stay up until the new ones land, so
        # "results on screen" is not an answer; a DIFFERENT set is.
        before = results(self.app.frame())
        self.app.clear_field("nav-search")
        self.app.type_into("nav-search", term)
        start = time.monotonic()
        self.app.key("ENTER")
        self.app.wait_for(lambda f: results(f) and results(f) != before,
                          timeout=timeout, what="results for %r" % term)
        return time.monotonic() - start

    def test_the_healthy_server_stays_responsive(self):
        other = os.environ.get("JMS_E2E_OTHER_SERVER",
                               "http://127.0.0.1:8097")
        if not _e2e_reachable(other):
            self.skipTest("no second server at %s" % other)
        host, _, port = other.split("//", 1)[1].partition(":")
        second = _relay.Relay((host, int(port or 80)))
        self.addCleanup(second.close)
        _flows.open_settings_tab(self.app, "servers")
        self.app.move_to("sv-add")
        self.app.press_until("ENTER", lambda f: _app.shown(f, "login-server"),
                             what="the add-server form")
        self.app.type_into("login-server", second.address)
        self.app.type_into("login-user", "qa-user")
        self.app.type_into("login-pass", _accounts.password_for(
            "qa-user", other), masked=True)
        seen = len(second.requests)
        self.app.key("ENTER")
        self.app.wait_for(lambda f: _app.shown(f, "row-libs"), timeout=60,
                          what="Home after adding the second server")
        # ITS home: the libraries were asked of the second server.
        self.assertTrue(any("/views" in p.lower() or "/items" in p.lower()
                            for _m, p in second.requests[seen:]),
                        "Home was not loaded from the server just added")
        self.relay.stall()
        self.assertTrue(self.relay.probe_silent())
        time.sleep(15)                          # health checks run into it
        # Round trips through Python and the healthy server -- a key that
        # only moves focus is the renderer's alone and proves nothing here.
        worst = max(self.search_round_trip(term)
                    for term in ("Eat", "Bananas", "Health"))
        self.assertLess(worst, 5.0, "a search on the healthy server took "
                                    "%.1f s while the other hung" % worst)
        # Control: the same trip with the healthy server stalled too must
        # NOT finish in time, or the timing above could not see a stall.
        second.stall()
        self.assertTrue(second.probe_silent())
        with self.assertRaises(_app.AppError,
                               msg="search answered with both servers "
                                   "hung: the timing measures nothing"):
            self.search_round_trip("Movie", timeout=5)
        second.restore()
        self.relay.restore()
        self.remove_the_server_at(second.address)
        self.assertEqual(0, self.app.quit(timeout=40))

    def addresses(self):
        reg = _flows.users(self.app.config_dir) or {}
        me = next(u for u in reg.get("users", [])
                  if u.get("id") == reg.get("active"))
        return [c.get("address") for c in me.get("credentials") or []]

    def remove_the_server_at(self, address):
        """Settings' Remove on that server's row: its saved login goes and
        the other one stays."""
        _flows.open_settings_tab(self.app, "servers")
        button = "sv-rm-%d" % self.addresses().index(address)
        self.app.wait_for(lambda f: _app.shown(f, button), timeout=15,
                          what="the second server's Remove")
        self.app.move_to(button)
        self.app.press_until("ENTER", lambda f: _app.shown(f, "dlg-ok"),
                             what="the Remove Server confirmation")
        self.app.move_to("dlg-ok")
        self.app.key("ENTER")
        self.assertTrue(_e2e.wait_for(
            lambda: address not in self.addresses(), timeout=15),
            "the removed server's login is still saved: %r"
            % self.addresses())
        self.assertIn(self.relay.address, self.addresses(),
                      "Remove took the other server's login")


class TheTokenNeverGoesToAReplacedServerTest(_PlaybackCase):
    """A saved address that another server has taken over (another Id) is
    asked who it is, and gets no token, on every path that dials it:
    startup, the health check, a reconnect after a cut. Only Try Anyway
    sends the token there, and the refusal leaves the login as it was.

    Each leg first requires that the relay was asked something since it
    began, or "no token" would be true of silence."""

    FRESH_LOGIN = True              # its own relay, repointed below
    CONF = {"health_check_interval": 4}

    def saved(self):
        reg = _flows.users(self.app.config_dir) or {}
        me = next(u for u in reg.get("users", [])
                  if u.get("id") == reg.get("active"))
        return (me.get("credentials") or [{}])[0]

    def tokens(self):
        return [(p, t) for p, t in list(self.relay.request_tokens) if t]

    def asked_since(self, n):
        return sum(1 for _m, p in list(self.relay.requests)[n:]
                   if p.lower().startswith("/system/info/public"))

    def no_token_after_probes(self, leg, probes, timeout):
        n = len(self.relay.requests)
        self.assertTrue(_e2e.wait_for(lambda: self.asked_since(n) >= probes,
                                      timeout=timeout),
                        "%s: the relay was asked nothing, so no token proves "
                        "nothing" % leg)
        self.assertEqual([], self.tokens(), "%s sent the token" % leg)

    def test_only_try_anyway_sends_it(self):
        other = os.environ.get("JMS_E2E_OTHER_SERVER",
                               "http://127.0.0.1:8097")
        if not _e2e_reachable(other):
            self.skipTest("no second server at %s" % other)
        before = self.saved()
        self.assertFalse(
            before.get("local_address"),
            "a home address was saved at sign-in, so the app has a way "
            "around the relay: %r" % before.get("local_address"))
        host, _, port = other.split("//", 1)[1].partition(":")
        self.app = _flows.relaunch(
            self.app, before_start=lambda: self.relay.repoint(
                (host, int(port or 80))))

        self.app.wait_for(lambda f: _app.shown(f, "conn-anyway"),
                          timeout=90, what="Try Anyway on the connecting "
                                           "screen")
        self.assertGreaterEqual(self.asked_since(0), 1,
                                "startup did not ask the address who it is")
        self.assertEqual([], self.tokens(), "startup sent the token")
        self.no_token_after_probes("the health check", 3, timeout=40)
        self.relay.cut()
        self.assertTrue(self.relay.probe_refused())
        time.sleep(6)
        self.relay.restore()
        self.no_token_after_probes("the reconnect after a cut", 2,
                                   timeout=40)

        self.app.move_to("conn-anyway")
        self.app.key("ENTER")
        self.assertTrue(_e2e.wait_for(self.tokens, timeout=30),
                        "Try Anyway sent no token either, so the legs above "
                        "could not have seen one")
        time.sleep(3)
        after = self.saved()
        self.assertEqual(before.get("Id"), after.get("Id"),
                         "the login took the other server's Id")
        self.assertEqual(before.get("AccessToken"), after.get("AccessToken"),
                         "the refusal blanked the saved token")
        self.assertEqual(0, self.app.quit(timeout=40))


class _GroupCase(_RemoteCase):
    """The app beside `bob`, a scripted real client
    (`_syncplay_live.LiveMember` -- a real websocket and session, a fake
    player)."""

    def before_login(self):
        from tests.e2e._syncplay_live import LiveGroup
        self.group = LiveGroup.build(("bob", "qa-admin"), tag="s4")
        self.addCleanup(self.group.close)
        self.addCleanup(lambda: self.group["bob"].leave())
        self.bob = self.group["bob"]

    def seated(self):
        return any("qa-user" in str(p)
                   for p in self.group.participants(self.bob))

    def dialog(self, button):
        self.app.move_to("nav-syncplay")
        self.app.press_until("ENTER", lambda f: _app.shown(f, button),
                             what="%s in the SyncPlay dialog" % button)
        self.app.move_to(button)
        self.app.key("ENTER")


class ASyncPlayGroupTest(_GroupCase):
    """Row 69 with the app as one member. The app joins from its own
    SyncPlay dialog; the group's play, pause, unpause and seek reach it;
    its own pause reaches the group; stopping HALTS rather than leaves
    (A2:209's decision, made here by the real browser, not a hand-set
    flag); Leave leaves."""

    def test_the_app_is_a_member(self):
        self.group.create("bob")
        self.dialog("sp-join-0")
        self.assertTrue(_e2e.wait_for(self.seated, timeout=20),
                        "joining from the dialog did not seat the app")
        film = self.movie(LONG_NAME)
        self.fresh(film)
        self.group.start([film], position_ticks=60 * TICKS, by="bob")
        self.assertTrue(_e2e.wait_for(
            lambda: self.playing(film) and (self.time_pos() or 0) > 55,
            timeout=45), "the group's play never reached the app")
        self.assertLess(abs(self.time_pos() - 60), 15)

        self.bob.api.pause_sync_play()
        self.assertTrue(_e2e.wait_for(lambda: self.app.prop("pause") is True,
                                      timeout=15), "the group's pause")
        self.bob.api.unpause_sync_play()
        self.assertTrue(_e2e.wait_for(lambda: self.app.prop("pause") is False,
                                      timeout=15), "the group's unpause")
        self.bob.api.seek_sync_play(200 * TICKS)
        self.assertTrue(_e2e.wait_for(
            lambda: abs((self.time_pos() or 0) - 200) < 10, timeout=20),
            "the group's seek (app at %r)" % self.time_pos())

        self.app.key("SPACE")
        self.assertTrue(_e2e.wait_for(lambda: self.bob.paused, timeout=15),
                        "the app's own pause never reached the group")
        self.app.key("SPACE")
        self.assertTrue(_e2e.wait_for(lambda: not self.bob.paused,
                                      timeout=15), "the app's unpause")

        # Stop: a halt, not a leave.
        from test_input_live import _InputCase
        _InputCase.leave_by_hud_back(self)
        time.sleep(5)
        self.assertTrue(self.seated(), "stopping left the group")

        self.dialog("sp-leave")
        self.assertTrue(_e2e.wait_for(lambda: not self.seated(), timeout=20),
                        "Leave did not leave")
        self.assertEqual(0, self.app.quit(timeout=30))


class AGroupDropsADownloadThatNoLongerMatchesTest(_GroupCase):
    """9cf78654, WEAK in the fix-coverage audit (gap 1): a film playing from
    its downloaded copy, and the app joins a group mid-film from the HUD. A
    group checks the copy's size against the server's, which ordinary
    playback does not, so a copy that no longer matches is swapped for the
    server's stream near the same position. "No longer matches" is staged
    by editing the catalog row's size: the server's file being replaced
    since the download is what that models."""

    CONF = {"prefer_downloaded": True}

    def menu(self):
        return next((n for n in self.app.frame().get("nodes", [])
                     if n.get("t") == "menu"), None)

    def test_joining_swaps_the_copy_for_the_stream(self):
        import sqlite3
        film = self.movie(LONG_NAME)          # long enough to join mid-film
        self.fresh(film)
        catalog = _flows.Catalog(self.app.config_dir)
        _flows.open_by_search(self.app, LONG_NAME, film)
        _flows.download_open_item(self.app, catalog, film)
        conn = sqlite3.connect(catalog.path, timeout=10)
        try:
            with conn:
                conn.execute("UPDATE downloads SET size_bytes = size_bytes + 1"
                             " WHERE item_id = ?", (film,))
        finally:
            conn.close()
        store = os.path.join(self.app.config_dir, "offline")
        path = self.play()
        self.assertTrue(path.startswith(store),
                        "the premise: the film did not play from its copy "
                        "(%r)" % path)
        self.assertTrue(_e2e.wait_for(lambda: (self.time_pos() or 0) > 5,
                                      timeout=30))
        # A group already PLAYING this film, near where the copy is. Not an
        # idle one: the server stops a session that joins an idle group
        # (IdleGroupState), which is not the case the swap is for -- the
        # first version of this test joined an idle group and passed on
        # Linux only because that Stop happened to land before the swap.
        self.group.create("bob")
        self.group.start([film], position_ticks=int(
            (self.time_pos() or 0) * TICKS), by="bob")
        items = self.open_hud_syncplay(lambda items: len(items) >= 3)
        # Rows: None (Disabled), New Group, then the groups.
        self.assertGreaterEqual(len(items), 3, "no group listed: %r" % items)
        self.highlight(len(items) - 1)
        at = self.time_pos() or 0
        self.app.key("ENTER")
        self.assertTrue(_e2e.wait_for(self.seated, timeout=20),
                        "joining from the HUD did not seat the app")
        self.assertTrue(_e2e.wait_for(
            lambda: (self.app.prop("path") or "").startswith("http"),
            timeout=30),
            "the stale copy kept playing in a group (path %r)"
            % self.app.prop("path"))
        self.assertTrue(_e2e.wait_for(lambda: self.time_pos() is not None,
                                      timeout=20))
        self.assertLess(abs(self.time_pos() - at), 20,
                        "the stream did not pick up near %.0f s (at %r)"
                        % (at, self.time_pos()))
        # Leave from the same menu: its first row, "None (Disabled)".
        self.open_hud_syncplay(lambda items: bool(items))
        self.highlight(0)
        self.app.key("ENTER")
        self.assertTrue(_e2e.wait_for(lambda: not self.seated(), timeout=20),
                        "leaving from the HUD did not leave")
        self.assertEqual(0, self.app.quit(timeout=30))

    def open_hud_syncplay(self, ready):
        """The HUD's SyncPlay menu, open, once its rows satisfy ``ready``:
        it asks the server for the groups as it opens, so they arrive a
        draw later. ENTER is what wakes the HUD for the keyboard (and it
        toggles pause; see leave_by_hud_back)."""
        self.app.press_until("ENTER", lambda f: _app.shown(f, "hud-syncplay"),
                             what="the HUD", retry_after=3)
        self.app.move_to("hud-syncplay")
        self.app.press_until("ENTER", lambda f: f.get("menu_open"),
                             what="the HUD's SyncPlay menu")
        _e2e.wait_for(lambda: ready((self.menu() or {}).get("items") or []),
                      timeout=15)
        return (self.menu() or {}).get("items") or []

    def highlight(self, row):
        """The menu's cursor starts on no row: the first DOWN lands on row
        1, the first UP on row 0."""
        if row == 0:
            self.app.key("UP")
        for _ in range(row):
            self.app.key("DOWN")
        self.app.wait_for(lambda f: f.get("nav_pidx") == row, timeout=5,
                          what="row %d highlighted" % row)


def _e2e_reachable(url):
    import urllib.request
    try:
        urllib.request.urlopen(url + "/System/Info/Public", timeout=3).read()
        return True
    except Exception:
        return False


if __name__ == "__main__":
    unittest.main()
