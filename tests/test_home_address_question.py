"""The one-time question about an unencrypted home address (#873).

Owner, 2026-12-12: "If a probe detects the http server is alive, it pulls the
server id and checks that it matches the expected one. If it does, it asks the
user once ... The choice is remembered between sessions. If the https address
is considered local according to the existing check, don't probe the http one."

Whether to ask is `ClientManager`'s, here against `_fake_jellyfin`; when the
question may come up is the browser's. `_fake_jellyfin` has no https door, so
the login's own address is one nothing answers at, except where a connect has
to succeed and is stubbed.
"""

if __name__ == "__main__":
    import os
    import sys

    sys.path.insert(0, os.path.dirname(
        os.path.dirname(os.path.abspath(__file__))))

import json
import threading
import unittest
from unittest import mock

from jellyfin_mpv_shim import users
from jellyfin_mpv_shim.mpvtk_browser.app import MpvtkBrowser
from jellyfin_mpv_shim.mpvtk_browser.gateway import PlayerGateway, deps

from tests._fake_jellyfin import FakeJellyfin, client_manager
from tests._shell_harness import (FakeController, FakeSource, _SyncPool,
                                  build_scene, ids)

HTTPS = "https://localhost:1"       # a name, and nothing listens
TAIL = "http://100.101.2.3:8096"


def _inline(target, name, args=()):
    target(*args)


class _Case(unittest.TestCase):
    def setUp(self):
        self.srv = FakeJellyfin()
        self.addCleanup(self.srv.close)
        self.home = self.srv.door()
        self.token = self.srv.issue("alice", "dev-p0")

    def login(self, **kw):
        return dict({"uuid": "saved", "Id": "SRV", "UserId": "id-alice",
                     "username": "alice", "Name": "Home", "address": HTTPS,
                     "local_address": self.home, "AccessToken": self.token},
                    **kw)

    def start(self, *logins, **kw):
        """The app as the GUI starts it."""
        self.cm, self.um = client_manager(
            self, {"p0": list(logins), "p1": []}, **kw)
        self.take(self.cm)

    def take(self, cm):
        self.cm = cm
        self.asked = []
        cm.on_home_address = lambda *found: self.asked.append(found[1])
        cm._spawn = _inline
        patcher = mock.patch.object(deps, "clientManager", cm)
        patcher.start()
        self.addCleanup(patcher.stop)

    def restart(self):
        """The same users.json, read by a new process."""
        from jellyfin_mpv_shim import clients
        um = users.UserManager()
        for module in (clients, users):
            patcher = mock.patch.object(module, "userManager", um)
            patcher.start()
            self.addCleanup(patcher.stop)
        cm = clients.ClientManager()
        self.addCleanup(cm.stop)
        cm.setup_client = lambda client, server, do_retries=True: None
        cm.load_credentials()
        self.take(cm)

    def connect(self):
        self.cm._disconnect_client(uuid=self.cm.credentials[0]["uuid"])
        return self.cm.connect_client(self.cm.credentials[0])

    def answer(self, allow):
        self.cm.answer_home_address(
            "p0", "saved", self.cm.credentials[0]["local_address"], allow)

    def saved(self):
        with open(self.users_file, encoding="utf-8") as f:
            return json.load(f)["users"][0]["credentials"][0]


class WhetherToAskTest(_Case):
    def test_a_merged_login_signed_in_at_home_is_not_asked(self):
        """Signing in over the home address is the answer, for a twin folded
        at load too (owner, 2026-12-19; docs/auth-headers.md section 5)."""
        self.start(self.login(address=self.home, local_address=None),
                   self.login(uuid="other", local_address=None))
        self.assertEqual((HTTPS, self.home), tuple(
            self.saved()[k] for k in ("address", "local_address")),
            "the premise: merged at load")
        self.assertIs(True, self.saved()["allow_insecure_local"])
        for _ in range(3):
            self.connect()
        self.assertEqual([], self.asked)

    def test_each_answer_is_remembered(self):
        for allow in (True, False):
            with self.subTest(allow=allow):
                self.start(self.login())
                self.connect()
                self.answer(allow)
                for _ in range(3):
                    self.restart()
                    self.assertEqual(allow, self.connect(),
                                     "the home address is the only door here")
                    self.assertEqual([], self.asked)
                    self.assertIs(allow, self.saved()["allow_insecure_local"])

    def test_yes_connects_over_it_and_says_so(self):
        self.start(self.login())
        self.cm.on_server_connected = lambda: self.asked.append("connected")
        self.assertFalse(self.connect())
        self.answer(True)
        self.assertEqual(["saved", "connected"], self.asked)
        self.assertEqual(
            self.home, self.cm.clients["saved"].config.data["auth.server"])

    def test_after_a_connect_that_worked_too(self):
        self.start(self.login())
        self.cm._authenticate_routes = lambda server, routes=None: (
            self.cm.client_factory(), None, False, [HTTPS])
        self.assertTrue(self.connect())
        self.assertEqual(["saved"], self.asked)

    def test_the_https_address_on_this_network_is_enough(self):
        self.start(self.login(), on_lan=True)
        self.cm._probe_server_id = \
            lambda address: "SRV" if address == HTTPS else self.fail(address)
        for _ in range(3):
            self.connect()
        self.assertEqual(([], []), (self.asked, self.srv.seen))

    def test_unless_it_is_dead_there(self):
        """Owner, 2026-12-13: "the public address can sometimes be dead on
        the home network, e.g. with split horizon DNS"."""
        self.start(self.login(), on_lan=True)
        self.assertFalse(self.connect())
        self.assertEqual(["saved"], self.asked)
        self.answer(True)
        for _ in range(3):
            self.assertTrue(self.connect())

    def test_only_an_address_that_answers_as_this_server(self):
        other = FakeJellyfin("OTHER")
        self.addCleanup(other.close)
        for label, address in {
            "another server": other.door(), "a name": self.srv.door(
                "localhost"), "nothing there": "http://127.0.0.1:1",
            "cleared": "", "never set": None, "encrypted": "https://10.0.0.5",
        }.items():
            with self.subTest(label):
                self.start(self.login(local_address=address))
                self.connect()
                self.assertEqual([], self.asked)

    def test_asked_once_it_does_answer(self):
        self.start(self.login())
        with mock.patch.object(self.cm, "_probe_server_id",
                               return_value=None):
            for _ in range(3):
                self.connect()
        self.assertEqual([], self.asked)
        self.connect()
        self.assertEqual(["saved"], self.asked)

    def test_no_token_goes_to_it(self):
        self.start(self.login())
        self.connect()
        self.assertEqual([("/system/info/public", None)],
                         [(p, t) for _d, p, t in self.srv.seen])

    def test_the_command_line_neither_asks_nor_uses_it(self):
        self.start(self.login())
        self.cm.on_home_address = type(self.cm).on_home_address
        for _ in range(3):
            self.assertFalse(self.connect())
        self.assertEqual([], self.srv.seen)

    def test_one_look_at_a_time(self):
        self.start(self.login())
        started, go, looks = threading.Event(), threading.Event(), []
        probe = self.cm._probe_server_id

        def slow(url):
            looks.append(url)
            started.set()
            go.wait(5)
            return probe(url)
        self.cm._probe_server_id = slow
        threads = []
        self.cm._spawn = lambda target, name, args=(): (
            threads.append(threading.Thread(target=target, args=args)),
            threads[-1].start())
        self.connect()
        self.assertTrue(started.wait(5))
        for _ in range(3):
            self.connect()
        go.set()
        for t in threads:
            t.join(5)
        self.assertEqual(([self.home], ["saved"]), (looks, self.asked))
        # ...and it can be looked at again after.
        self.connect()
        for t in threads:
            t.join(5)
        self.assertEqual(2, len(looks))

    def test_an_answer_belongs_to_the_login_not_the_address(self):
        self.start(self.login(local_address="http://127.0.0.1:1"))
        self.answer(False)
        self.cm.set_local_address("saved", self.home)
        self.connect()
        self.assertEqual([], self.asked)


class WhatTheAnswerIsAboutTest(_Case):
    """The question is about the address that was found to answer, and the
    profile it was found for. Both can have changed by the time it is
    drawn, and again by the time it is answered."""

    def start(self, *logins):
        super().start(*(logins or (self.login(),)))
        self.b = MpvtkBrowser(app=None, source=FakeSource(),
                              controller=PlayerGateway())
        self.b._pool = _SyncPool()
        self.b._refresh_downloaded = lambda: None
        self.cm.on_home_address = self.b.on_home_address

    def up(self):
        self.b._ask_home_address()
        return self.b._dialog is not None

    def test_an_address_changed_before_it_was_drawn(self):
        self.start()
        self.connect()
        other = self.srv.door()
        for address in ("http://10.0.0.9:8096", "", None):
            self.cm.credentials[0]["local_address"] = address
            self.assertFalse(self.up(), address)
        # ...and the new one is asked about once it has answered.
        self.cm.credentials[0]["local_address"] = other
        self.connect()
        self.assertTrue(self.up())
        nodes, _h = build_scene(self.b, (1600, 900))
        self.assertIn(other, " ".join(n.get("text") or "" for n in nodes))

    def test_an_address_changed_under_the_question(self):
        for allow, button in ((True, "dlg-ok"), (False, "dlg-cancel")):
            with self.subTest(allow=allow):
                self.start()
                self.connect()
                self.assertTrue(self.up())
                _n, h = build_scene(self.b, (1600, 900))
                self.cm.credentials[0]["local_address"] = self.srv.door()
                self.cm.save_credentials()
                h[button]["click"]()
                self.assertNotIn("allow_insecure_local", self.saved())
                # Nobody has been asked about this one.
                self.connect()
                self.assertTrue(self.up())

    def test_a_look_at_the_old_address_does_not_hold_up_the_new_one(self):
        self.start()
        jobs = []
        self.cm._spawn = lambda target, name, args=(): jobs.append(target)
        self.connect()
        self.cm.credentials[0]["local_address"] = new = self.srv.door()
        self.connect()
        for job in jobs:
            job()
        self.assertEqual([("p0", "saved", new)], self.b._home_waiting)

    def test_answered_as_the_profile_is_switched(self):
        for allow, button in ((True, "dlg-ok"), (False, "dlg-cancel")):
            with self.subTest(allow=allow):
                self.start()
                self.connect()
                self.assertTrue(self.up())
                _n, h = build_scene(self.b, (1600, 900))
                self.cm.switch_user("p1")
                h[button]["click"]()
                self.assertIs(allow, self.saved()["allow_insecure_local"])
                self.assertEqual({}, self.cm.clients)
                self.cm.switch_user("p0")
                self.assertIs(allow, self.cm.credentials[0][
                    "allow_insecure_local"])

    def test_it_is_not_asked_of_another_profile(self):
        self.start()
        self.connect()
        self.cm.switch_user("p1")
        self.assertFalse(self.up())
        self.cm.switch_user("p0")       # connects, and so looks again
        self.assertTrue(self.up())

    def test_a_look_that_ends_after_a_switch_says_nothing(self):
        self.start()
        jobs = []
        self.cm._spawn = lambda target, name, args=(): jobs.append(target)
        self.connect()
        self.cm.switch_user("p1")
        for job in jobs:
            job()
        self.assertEqual([], self.b._home_waiting)


class TheLocalAddressDialogTest(_Case):
    """The box left alone is not an answer (the dialog passes None)."""

    def test_an_address_typed_and_nothing_said_is_asked_about(self):
        self.start(self.login(local_address=None))
        PlayerGateway().set_local_address("saved", self.home, None)
        self.assertNotIn("allow_insecure_local", self.saved())
        self.assertEqual(["saved"], self.asked)

    def test_the_box_is_an_answer(self):
        for allow in (True, False):
            self.start(self.login(local_address=None))
            PlayerGateway().set_local_address("saved", self.home, allow)
            self.assertIs(allow, self.saved()["allow_insecure_local"])
            self.assertEqual([], self.asked)
            # ...and typing another address later does not take it back.
            PlayerGateway().set_local_address("saved", "", None)
            self.assertIs(allow, self.saved()["allow_insecure_local"])

    def test_what_the_dialog_passes(self):
        for before in (True, False):
            for clicks in range(3):
                with self.subTest(before=before, clicks=clicks):
                    ctl, calls = FakeController(), []
                    ctl.set_local_address = lambda *a: (
                        calls.append(a) or (True, None))
                    b = MpvtkBrowser(app=None, source=FakeSource(),
                                     controller=ctl)
                    b._pool = _SyncPool()
                    b._open_local_address(
                        {"uuid": "u1", "address": HTTPS, "local_address": "",
                         "allow_insecure_local": before})
                    for _ in range(clicks):
                        build_scene(b, (1280, 720))[1]["la-insecure"][
                            "click"]()
                    _n, h = build_scene(b, (1280, 720))
                    h["la-addr"]["change"]("http://10.0.0.5:8096")
                    h["la-ok"]["click"]()
                    self.assertEqual(
                        [("u1", "http://10.0.0.5:8096",
                          not before if clicks % 2 else None)], calls)


    def test_it_mentions_tailscale_while_the_address_is_one(self):
        b = MpvtkBrowser(app=None, source=FakeSource(),
                         controller=FakeController())
        b._open_local_address({"uuid": "u1", "address": HTTPS,
                               "local_address": "http://10.0.0.5:8096"})
        for typed, says in ((TAIL, True), (TAIL + "/x", True),
                            ("http://10.0.0.5", False), (TAIL, True)):
            _n, h = build_scene(b, (1280, 720))
            with mock.patch.object(b, "invalidate") as invalidate:
                h["la-addr"]["change"](typed)
            nodes, _h = build_scene(b, (1280, 720))
            self.assertEqual(says, any("If this is a Tailscale" in (
                n.get("text") or "") for n in nodes), typed)
            self.assertEqual(typed != TAIL + "/x", invalidate.called,
                             "repaints when the note comes or goes")


class WhatItSaysTest(_Case):
    def test_tailscale(self):
        self.start(self.login())
        def ask(uuid):
            return PlayerGateway().home_address_question(
                "p0", uuid, self.cm.credentials[0]["local_address"])
        self.assertEqual({"name": "Home", "address": self.home,
                          "tailscale": False}, ask("saved"))
        self.cm.credentials[0]["local_address"] = TAIL
        self.assertTrue(ask("saved")["tailscale"])
        self.cm.credentials[0]["local_address"] = "http://nas.x.ts.net:8096"
        self.assertIsNone(ask("saved"))
        self.assertIsNone(ask("another"))

    def test_an_address_as_it_is_typed(self):
        self.start(self.login())
        says = PlayerGateway().is_tailscale_address
        for typed in ("http://100.101.2.3", "100.101.2.3:8096",
                      " 100.64.0.1 ", "[fd7a:115c:a1e0::5]"):
            self.assertTrue(says(typed), typed)
        for typed in ("", "http://", "http://[", "100.", "100.1.2.3",
                      "10.0.0.5", "nas.x.ts.net"):
            self.assertFalse(says(typed), typed)


class WhenItComesUpTest(unittest.TestCase):
    def setUp(self):
        self.ctl = FakeController()
        self.questions = {u: {"name": "Server " + u, "tailscale": False,
                              "address": "http://10.0.0.5:8096"}
                          for u in ("u1", "u2")}
        self.answers = []
        self.ctl.home_address_question = (
            lambda p, u, a: self.questions.get(u))
        self.ctl.answer_home_address = lambda p, u, a, allow: (
            self.questions.pop(u), self.answers.append((u, allow)))
        self.b = MpvtkBrowser(app=None, source=FakeSource(),
                              controller=self.ctl)
        self.b.server = "srv1"
        self.b._pool = _SyncPool()

    def look(self, uuid):
        """What `ClientManager._check_home_address` says when one answers."""
        self.b.on_home_address("p0", uuid, "http://10.0.0.5:8096")

    def scene(self):
        nodes, handlers = build_scene(self.b, (1600, 900))
        self.texts = " ".join(n.get("text") or "" for n in nodes)
        self.found = ids(nodes)
        return handlers

    def up(self):
        self.scene()
        return "dlg-ok" in self.found and "home address?" in self.texts

    def test_every_way_out_is_an_answer_and_the_next_one_follows(self):
        ways = {"allow": (True, lambda: self.scene()["dlg-ok"]["click"]()),
                "stay": (False,
                         lambda: self.scene()["dlg-cancel"]["click"]()),
                "back": (False, lambda: self.b.on_back()),
                "escape": (False, lambda: self.b._dialog().on_dismiss())}
        for label, (allow, leave) in ways.items():
            with self.subTest(label):
                self.setUp()
                for uuid in ("u1", "u2", "u1"):
                    self.look(uuid)
                for uuid in ("u1", "u2"):
                    self.assertTrue(self.up())
                    self.assertIn("Server " + uuid, self.texts)
                    self.assertIn("http://10.0.0.5:8096", self.texts)
                    self.assertNotIn("Tailscale", self.texts)
                    leave()
                self.assertFalse(self.up())
                self.assertEqual([("u1", allow), ("u2", allow)],
                                 self.answers)
                # A look that was under way when it was answered.
                self.questions["u1"] = {}
                self.look("u1")
                self.assertFalse(self.up())

    def test_a_late_look_while_the_answer_is_being_saved(self):
        self.ctl.answer_home_address = lambda p, u, a, allow: None
        for _ in range(2):
            self.look("u1")
        self.assertTrue(self.up())
        self.scene()["dlg-cancel"]["click"]()
        for _ in range(3):
            self.look("u1")
            self.assertFalse(self.up())

    def test_it_is_put_up_once(self):
        self.look("u1")
        self.scene()
        dialog = self.b._dialog
        for _ in range(3):
            self.scene()
            self.assertIs(dialog, self.b._dialog)

    def test_it_waits_for_whatever_is_open(self):
        self.b._message("Something else")
        self.look("u1")
        for _ in range(3):
            self.assertFalse(self.up())
            self.assertIn("Something else", self.texts)
        self.b._close_dialog()
        self.assertTrue(self.up())

    def test_a_dialog_that_takes_its_place_does_not_answer_it(self):
        self.look("u1")
        for _ in range(3):
            self.assertTrue(self.up())
            self.b._message("Something else")
            self.assertFalse(self.up())
            self.b._close_dialog()
        self.assertTrue(self.up())
        self.assertEqual([], self.answers)

    def test_a_film_a_menu_and_a_locked_profile_hold_it(self):
        self.look("u1")

        def film(on):
            self.b._browsing = not on

        def menu(on):
            self.b._menu = ({"kind": "history", "x": 0, "y": 0, "entries": []}
                            if on else None)

        def locked(on):
            self.b._locked = on
        for hold in (film, menu, locked):
            with self.subTest(hold.__name__):
                hold(True)
                with mock.patch("jellyfin_mpv_shim.mpvtk_browser.app."
                                "window_chrome.history_menu_node",
                                return_value=None):
                    for _ in range(3):
                        self.scene()
                        self.assertIsNone(self.b._dialog)
                hold(False)
        self.assertTrue(self.up())

    def test_the_screens_it_stays_off(self):
        from jellyfin_mpv_shim.mpvtk_browser.app import NO_QUESTIONS
        self.assertEqual({"login", "locked", "cast", "reader", "comic"},
                         NO_QUESTIONS)
        self.look("u1")
        self.b.show_login()
        self.assertFalse(self.up())
        self.b.show_connecting()
        self.assertTrue(self.up(), "the address may be what connects it")

    def test_a_login_that_is_gone_is_not_asked_about(self):
        """Its profile was switched away from before there was room."""
        self.look("u1")
        self.look("u2")
        del self.questions["u1"]
        self.assertTrue(self.up())
        self.assertIn("Server u2", self.texts)
        # ...and it is asked about when its profile is back.
        self.scene()["dlg-cancel"]["click"]()
        self.questions["u1"] = {"name": "Server u1", "address": TAIL,
                                "tailscale": True}
        self.look("u1")
        self.assertTrue(self.up())
        self.assertIn("If this is a Tailscale address", self.texts)


if __name__ == "__main__":
    unittest.main()
