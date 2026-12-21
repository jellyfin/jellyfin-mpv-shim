"""The one-time question about an unencrypted home address, in the app (#873).

The https address cannot be reached, the home one answers, and the question
comes up on the connecting screen: the case where a yes helps most.

The other half, an https address that connects, cannot be had here. Every door
this machine can open is on this machine's network, and then nothing is asked,
by the owner's rule. `test_after_a_connect_that_worked_too` and
`test_the_https_address_on_this_network_is_enough` in
tests/test_home_address_question.py stand in for it.
"""

import json
import os
import shutil
import sys
import tempfile
import time
import unittest
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _app  # noqa: E402
import _e2e  # noqa: E402
import _flows  # noqa: E402
import _relay  # noqa: E402
from test_offline_sync import _server_id_at  # noqa: E402
from test_playback_lifecycle import _PlaybackCase, _backend  # noqa: E402


@_e2e.require_server_and_mpv
class AnUnencryptedHomeAddressIsAskedAboutTest(_PlaybackCase):
    def edit_login(self):
        path = os.path.join(self.app.config_dir, "users.json")
        with open(path, encoding="utf-8") as f:
            users = json.load(f)
        login = users["users"][0]["credentials"][0]
        login.update(address="https://jellyfin.invalid",
                     local_address=self.relay.address)
        login.pop("allow_insecure_local", None)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(users, f)

    def answer(self):
        users = _flows.users(self.app.config_dir)
        return users["users"][0]["credentials"][0].get(
            "allow_insecure_local", "not asked")

    def setUp(self):
        super().setUp()
        self.assertEqual(0, self.app.quit())
        self.edit_login()
        self.app = _app.App(backend=self.app.backend,
                            config_dir=self.app.config_dir)
        self.app.start(timeout=90)
        self.asked()

    def asked(self):
        frame = self.app.wait_for(
            lambda f: "Use your home address?" in _app.texts(f), timeout=60,
            what="the question about the home address")
        self.assertIn(self.relay.address, " ".join(_app.texts(frame)))
        self.assertEqual("not asked", self.answer())

    def test_allow_opens_the_library_over_it(self):
        self.app.move_to("dlg-ok")
        self.app.key("ENTER")
        self.app.wait_for(lambda f: _app.shown(f, "row-libs"), timeout=60,
                          what="Home, over the home address")
        self.assertIs(True, self.answer())
        for _ in range(2):
            self.app = _flows.relaunch(self.app)
            self.app.wait_for(lambda f: _app.shown(f, "row-libs"),
                              timeout=60, what="Home, with no question")

    def test_esc_is_no_and_it_does_not_ask_again(self):
        self.app.key("ESC")
        self.app.wait_for(
            lambda f: "Use your home address?" not in _app.texts(f),
            what="the question to go")
        self.assertEventually(lambda: self.answer() is False,
                              "Esc stored nothing")
        self.app = _flows.relaunch(self.app,
                                   before_start=self.relay.requests.clear)
        self.app.wait_for(lambda f: _app.shown(f, "conn-retry"), timeout=60,
                          what="the connecting screen to give up")
        self.assertNotIn("Use your home address?",
                         _app.texts(self.app.frame()))
        self.assertEqual([], list(self.relay.requests),
                         "the home address was used, or looked at, after a no")



@_e2e.require_server_and_mpv
class TwoDoorsTest(unittest.TestCase):
    """One server behind two relays: A, signed in to as
    ``http://localhost:<A>`` (a name), and H, written in as the home address.
    Relays on both doors, so nothing depends on what 127.0.0.1:8096 is on
    the machine running this.

    ``localhost`` resolves to loopback, which is this network, so by the
    owner's rule (`clients.routes_for`, 2026-11-22) A is used alone while it
    answers; H only when A does not. Both are http, so the consent question
    is not reached here."""

    def setUp(self):
        host, _, port = _e2e.SERVER.split("//", 1)[1].partition(":")
        upstream = (host, int(port or 80))
        self.a = _relay.Relay(upstream)
        self.addCleanup(self.a.close)
        self.h = _relay.Relay(upstream)
        self.addCleanup(self.h.close)
        self.address = "http://localhost:%d" % self.a.port
        self.app = _app.App(backend=_backend())
        self.addCleanup(lambda: self.app.close())
        self.app.start()
        _flows.login(self.app, self.a, address=self.address)

    def login(self):
        users = _flows.users(self.app.config_dir)
        return users["users"][0]["credentials"][0]

    def set_home(self, address):
        path = os.path.join(self.app.config_dir, "users.json")
        with open(path, encoding="utf-8") as f:
            users = json.load(f)
        users["users"][0]["credentials"][0]["local_address"] = address
        with open(path, "w", encoding="utf-8") as f:
            json.dump(users, f)

    @staticmethod
    def tokens(relay):
        return [t for _p, t in list(relay.request_tokens) if t]

    def test_the_servers_own_local_address_is_offered_if_it_answers(self):
        with urllib.request.urlopen(
                _e2e.SERVER.rstrip("/") + "/System/Info/Public",
                timeout=10) as resp:
            info = json.load(resp)
        offered = (info.get("LocalAddress") or "").rstrip("/")
        answers = bool(offered) and _server_id_at(offered) == info.get("Id")
        saved = (self.login().get("local_address") or "").rstrip("/")
        if answers:
            self.assertEqual(offered, saved, "the server's own address, "
                             "which answers as it, was not saved as home")
        else:
            self.assertEqual("", saved, "%s does not answer as this server "
                             "and was saved anyway" % offered)
        self.assertEqual(self.address, self.login().get("address"))

    def test_the_address_while_it_answers_then_home(self):
        def relaunch():
            def clear():
                self.set_home(self.h.address)
                self.a.requests.clear()
                self.a.request_tokens.clear()
                self.h.requests.clear()
                self.h.request_tokens.clear()
            self.app = _flows.relaunch(self.app, before_start=clear)

        relaunch()
        self.app.wait_for(lambda f: _app.shown(f, "row-libs"), timeout=90,
                          what="Home over the address")
        self.assertTrue(self.tokens(self.a), "nothing went over the address")
        self.assertEqual([], self.tokens(self.h),
                         "home was used while the address answered")

        self.a.cut()
        self.assertTrue(self.a.probe_refused())
        relaunch()
        self.app.wait_for(lambda f: _app.shown(f, "row-libs"), timeout=90,
                          what="Home over the home address")
        self.assertTrue(self.tokens(self.h),
                        "the home address was not used with the address down")
        self.assertEqual(0, self.app.quit(timeout=30))



@_e2e.require_server_and_mpv
class RealHttpsTest(unittest.TestCase):
    """An https address served for real: relay T terminates TLS with a CA
    the app trusts through `tls_server_ca`, signed in to as
    ``https://localhost:<T>``. Relay H is an http home address. The consent
    half of #873 (`clients.local_route_allowed`): an http home under an https
    address needs the user's yes."""

    def setUp(self):
        tmp = tempfile.mkdtemp(prefix="jms-e2e-tls-")
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        tls = _relay.make_tls(tmp)
        if tls is None:
            self.skipTest("openssl is not installed")
        host, _, port = _e2e.SERVER.split("//", 1)[1].partition(":")
        upstream = (host, int(port or 80))
        self.t = _relay.Relay(upstream, tls=tls)
        self.addCleanup(self.t.close)
        self.h = _relay.Relay(upstream)
        self.addCleanup(self.h.close)
        self.app = _app.App(backend=_backend(),
                            conf={"tls_server_ca": tls[1]})
        self.addCleanup(lambda: self.app.close())
        self.app.start()
        _flows.login(self.app, self.t,
                     address="https://localhost:%d" % self.t.port)

    def relaunch(self, consent):
        def arrange():
            path = os.path.join(self.app.config_dir, "users.json")
            with open(path, encoding="utf-8") as f:
                users = json.load(f)
            login = users["users"][0]["credentials"][0]
            login["local_address"] = self.h.address
            if consent:
                login["allow_insecure_local"] = True
            else:
                login.pop("allow_insecure_local", None)
            with open(path, "w", encoding="utf-8") as f:
                json.dump(users, f)
            for relay in (self.t, self.h):
                relay.requests.clear()
                relay.request_tokens.clear()
        self.app = _flows.relaunch(self.app, before_start=arrange)

    @staticmethod
    def tokens(relay):
        return [t for _p, t in list(relay.request_tokens) if t]

    def test_https_wins_while_it_answers(self):
        self.relaunch(consent=True)
        self.app.wait_for(lambda f: _app.shown(f, "row-libs"), timeout=90,
                          what="Home over https")
        self.assertTrue(self.tokens(self.t), "nothing went over https")
        self.assertEqual([], self.tokens(self.h),
                         "the http home was used while https answered")
        self.assertEqual(0, self.app.quit(timeout=30))

    def test_a_dead_https_does_not_open_the_http_home_unasked(self):
        self.t.cut()
        self.relaunch(consent=False)
        self.app.wait_for(
            lambda f: "Use your home address?" in _app.texts(f), timeout=90,
            what="the question about the home address")
        time.sleep(3)
        self.assertEqual([], self.tokens(self.h),
                         "the http home got the token before a yes")

    def test_with_consent_a_dead_https_falls_back_to_home(self):
        self.t.cut()
        self.relaunch(consent=True)
        self.app.wait_for(lambda f: _app.shown(f, "row-libs"), timeout=90,
                          what="Home over the http home address")
        self.assertTrue(self.tokens(self.h),
                        "the home address was not used after a yes")
        self.assertEqual(0, self.app.quit(timeout=30))


if __name__ == "__main__":
    unittest.main()
