"""The sign-in form and the Local Address dialog around one pending sign-in.

Whether a sign-in counts is `tests/test_sign_ins.py`. This is what the screen
does meanwhile.
"""

if __name__ == "__main__":
    import os
    import sys

    sys.path.insert(0, os.path.dirname(
        os.path.dirname(os.path.abspath(__file__))))

import unittest

from jellyfin_mpv_shim.mpvtk_browser.app import MpvtkBrowser
from jellyfin_mpv_shim.sign_in import CANCELLED, TIMED_OUT

from tests._shell_harness import (FakeController, FakeSource, _DeferredPool,
                                  build_scene, ids)

TYPED = {"server": "http://a", "user": "alice", "pass": "hunter2"}


class _Form(unittest.TestCase):
    def setUp(self):
        self.ctl = FakeController()
        self.b = MpvtkBrowser(app=None, source=FakeSource(),
                              controller=self.ctl)
        self.b.server = "srv1"
        self.pool = self.b._pool = _DeferredPool()

    def scene(self):
        nodes, handlers = build_scene(self.b, (1600, 900))
        self.texts = [n.get("text") or "" for n in nodes]
        self.dis = {n["id"] for n in nodes if n.get("dis")}
        self.found = ids(nodes)
        return handlers

    def connect(self):
        self.b.show_login()
        self.pool.drain()               # the network scan
        self.b._login.update(TYPED)
        self.scene()["login-connect"]["click"]()

    def says(self, text):
        return any(text in t for t in self.texts)


class WhileOneIsPendingTest(_Form):
    def assert_locked(self):
        h = self.scene()
        for box in ("login-server", "login-user", "login-pass"):
            self.assertNotIn(box, self.found, "can still be typed in")
        for button in ("login-connect", "login-qc"):
            self.assertIn(button, self.dis)
        self.assertTrue(self.says("Connecting"))
        self.assertTrue(self.says("http://a") and self.says("alice"),
                        "does not say which one is pending")
        self.assertNotIn("login-cancel", self.dis)
        return h

    def test_the_form_is_locked_and_cancel_is_not(self):
        self.connect()
        pending = self.ctl.pending_sign_in()
        for _ in range(3):
            self.assert_locked()
        self.assert_locked()["login-cancel"]["click"]()
        self.assertEqual(CANCELLED, pending.reason)
        self.scene()
        self.assertEqual("login", self.b.route["kind"])
        self.assertIn("login-server", self.found)
        self.assertEqual(TYPED, self.b._login, "what was typed is gone")
        self.assertFalse(self.says("Connecting"))
        # ...and its answer, when it comes, says nothing here.
        self.b._login_error = "something newer"
        self.pool.drain()
        self.assertEqual("something newer", self.b._login_error)

    def test_enter_starts_no_second_one(self):
        self.connect()
        for _ in range(3):
            self.b._do_login()
        self.assertEqual(1, len(self.pool.queued))
        self.assertIsNone(self.ctl.pending_sign_in().reason)

    def test_a_form_opened_again_shows_it(self):
        self.connect()
        for _ in range(3):
            self.b.go_back()
            self.b.show_login()
            self.assert_locked()

    def test_at_the_limit_the_form_says_so_and_can_be_used(self):
        self.connect()
        for _ in range(3):
            attempt = self.ctl.pending_sign_in()
            self.ctl.sign_ins._expire(attempt)
            h = self.scene()
            self.assertTrue(self.says("took too long"))
            self.assertFalse(self.says("Connecting"))
            h["login-connect"]["click"]()
            self.assertIsNot(attempt, self.ctl.pending_sign_in())
            self.assert_locked()

    def test_given_up_on_while_the_server_has_the_password(self):
        """The form is free, and says why it cannot start the next one."""
        for how in (CANCELLED, TIMED_OUT):
            with self.subTest(how=how):
                self.connect()
                attempt = self.ctl.pending_sign_in()
                self.ctl.sign_ins.sending(attempt)
                if how == CANCELLED:
                    self.scene()["login-cancel"]["click"]()
                else:
                    self.ctl.sign_ins._expire(attempt)
                for _ in range(3):
                    h = self.scene()
                    self.assertIn("login-server", self.found)
                    self.assertFalse(self.says("Connecting"))
                    h["login-connect"]["click"]()
                    self.scene()
                    self.assertTrue(self.says("still in progress"))
                    self.assertFalse(self.says("took too long"))
                    self.assertEqual(1, len(self.pool.queued))
                self.pool.drain()                   # its answer
                h = self.scene()
                self.assertFalse(self.says("still in progress"),
                                 "nothing says that it can be tried now")
                h["login-connect"]["click"]()
                self.assert_locked()
                self.ctl.cancel_sign_in(self.ctl.pending_sign_in())
                self.pool.drain()
                self.b.go_back()

    def test_the_library_refreshing_meanwhile(self):
        """Any server that reconnects does this (`ui._on_server_connected`),
        and the form's answer was dropped with the page loads."""
        for answer, shown in ((False, "check your details"), ("srv1", None)):
            with self.subTest(answer=answer):
                self.connect()
                form = self.b.route
                self.ctl.add_server = lambda *a: (
                    self.ctl.sign_ins.finish(a[-1]), answer)[1]
                for _ in range(3):
                    self.b.set_source(FakeSource(), server_uuid="srv1",
                                      keep_place=True)
                self.assertIs(form, self.b.route, "the premise")
                self.pool.drain()
                self.scene()
                self.assertFalse(self.says("Connecting"))
                if shown:
                    self.assertTrue(self.says(shown))
                    self.b.go_back()
                else:
                    self.assertNotEqual("login", self.b.route["kind"])

    def test_the_answer_waits_on_a_form_that_was_gone_forward_from(self):
        self.connect()
        self.ctl.add_server = lambda *a: (
            self.ctl.sign_ins.finish(a[-1]), False)[1]
        self.b.navigate({"kind": "settings"})
        here = self.b.route
        self.pool.drain()
        self.assertIs(here, self.b.route)
        self.b.go_back()
        self.scene()
        self.assertTrue(self.says("check your details"))

    def test_it_is_not_told_to_another_form(self):
        self.connect()
        self.ctl.add_server = lambda *a: (
            self.ctl.sign_ins.finish(a[-1]), False)[1]
        self.b.go_back()
        self.b.show_login()
        self.b._login_error = "this form's own"
        self.pool.drain()
        self.assertEqual("this form's own", self.b._login_error)

    def test_a_quick_connect_that_timed_out_after_its_approval(self):
        self.b.show_login()
        self.b._login["server"] = "http://a"
        self.scene()["login-qc"]["click"]()
        self.scene()
        self.assertIn("login-qc-cancel", self.found)
        self.ctl.sign_ins.cancel(self.b.route["_attempt"], TIMED_OUT)
        h = self.scene()
        self.assertNotIn("login-qc-cancel", self.found)
        self.assertTrue(self.says("took too long"))
        h["login-connect"]["click"]()
        self.assertNotIn("login-qc-cancel", (self.scene(), self.found)[1],
                         "the old code is back")

    def test_a_form_left_behind_by_a_sign_in_that_works(self):
        """`done` is dropped with the form, and the new server would be
        missing until something reconnected."""
        self.connect()
        self.b.go_back()
        source = FakeSource()
        source.servers = lambda: [{"uuid": "srv1", "name": "Home"},
                                  {"uuid": "new", "name": "New"}]
        self.ctl.rebuild_source = lambda: source
        self.ctl.add_server = lambda *a: "new"
        route = self.b.route
        self.pool.drain()
        self.assertIs(source, self.b.source)
        self.assertEqual("srv1", self.b.server)
        self.assertIs(route, self.b.route, "it moved the screen")


    def test_one_that_finishes_after_the_next_was_started(self):
        """It is written and still connecting; the slot is free, and the
        next one is typed into the same form."""
        source = FakeSource()
        self.ctl.rebuild_source = lambda: source
        for _ in range(3):
            self.connect()
            form = self.b.route
            self.ctl.sign_ins.finish(form["_attempt"])
            self.ctl.add_server = lambda server, *a: (
                self.ctl.sign_ins.finish(a[-1]),
                "new" if server == "http://a" else False)[1]
            self.b._login_error = None
            self.b._login.update(server="http://b", **{"pass": "for b"})
            self.scene()["login-connect"]["click"]()
            first, second = self.pool.queued
            del self.pool.queued[:]
            self.pool.queued.append(first)
            self.pool.drain()
            self.assertIs(form, self.b.route, "the first took the form away")
            self.assertEqual("for b", self.b._login["pass"])
            self.assertIs(source, self.b.source, "and its server is missing")
            self.pool.queued.append(second)
            self.pool.drain()
            self.scene()
            self.assertTrue(self.says("check your details"))
            self.b.go_back()


class LocalAddressSaveTest(_Form):
    def setUp(self):
        super().setUp()
        self.saves = []
        self.ctl.set_local_address = lambda *a: (
            self.saves.append(a) or (True, "answered"))
        self.b._open_local_address({"uuid": "u1", "address": "http://a",
                                    "local_address": ""})

    def test_it_waits_for_a_sign_in_and_says_why(self):
        pending = self.ctl.begin_sign_in()
        for _ in range(3):
            h = self.scene()
            self.assertIn("la-ok", self.dis)
            self.assertTrue(self.says("still in progress"))
            h["la-addr"]["submit"]("http://192.168.1.2:8096")
        self.assertIsNotNone(self.b._dialog, "Enter closed it unsaved")
        self.ctl.cancel_sign_in(pending)
        h = self.scene()
        self.assertNotIn("la-ok", self.dis)
        self.assertFalse(self.says("still in progress"))
        h["la-ok"]["click"]()
        self.pool.drain()
        self.assertEqual(1, len(self.saves))

    def test_it_waits_for_the_answer_to_one_that_was_cancelled(self):
        """The save would be refused: the slot is the request's."""
        attempt = self.ctl.begin_sign_in()
        self.ctl.sign_ins.sending(attempt)
        self.ctl.cancel_sign_in(attempt)
        for _ in range(3):
            h = self.scene()
            self.assertIn("la-ok", self.dis)
            self.assertTrue(self.says("still in progress"))
            h["la-addr"]["submit"]("http://192.168.1.2:8096")
            self.assertIsNotNone(self.b._dialog)
        self.ctl.sign_ins.finish(attempt)
        self.scene()["la-ok"]["click"]()
        self.pool.drain()
        self.assertEqual(1, len(self.saves))

    def test_it_does_not_wait_for_a_quick_connect_showing_its_code(self):
        self.ctl.begin_sign_in(waiting=True)
        self.scene()["la-ok"]["click"]()
        self.pool.drain()
        self.assertEqual(1, len(self.saves))


if __name__ == "__main__":
    unittest.main()
