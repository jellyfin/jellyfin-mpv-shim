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
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _app  # noqa: E402
import _e2e  # noqa: E402
import _flows  # noqa: E402
from test_playback_lifecycle import _PlaybackCase  # noqa: E402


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


if __name__ == "__main__":
    unittest.main()
