"""touch_scroll (#870): the Python half. The gesture itself is the renderer's
and is tested in tests/lua/test_renderer.lua ("drag to scroll")."""

# Run as a script, this is what puts the repo root on sys.path -- without
# it `jellyfin_mpv_shim` resolves to whatever is pip-installed. A no-op
# under `discover`; tests/test_module_paths.py is the guard.
if __name__ == "__main__":
    import os
    import sys

    sys.path.insert(0, os.path.dirname(
        os.path.dirname(os.path.abspath(__file__))))

import json
import unittest

from jellyfin_mpv_shim import conf
from jellyfin_mpv_shim.mpvtk.app import MpvtkApp

from tests.integration._harness import FakeMPV


class _Setting:
    def setUp(self):
        saved = conf.settings.touch_scroll
        self.addCleanup(setattr, conf.settings, "touch_scroll", saved)


class PayloadTest(_Setting, unittest.TestCase):
    def _touch(self, value):
        conf.settings.touch_scroll = value
        app = MpvtkApp.attach(FakeMPV(), ext=False)
        app.push_scroll_config()
        payload = next(c for c in app.backend.mpv.commands
                       if c[0] == "script-message" and c[1] == "mpvtk-wheel")
        return json.loads(payload[2])["touch"]

    def test_the_setting_is_forwarded_as_is(self):
        self.assertEqual(self._touch(True), "on")
        self.assertEqual(self._touch(False), "off")

    def test_a_fresh_profile_scrolls(self):
        """Owner, 2026-12-12: on by default, off in Settings for whoever
        does not like it."""
        self.assertEqual(self._touch(conf.Settings().touch_scroll), "on")

    def test_a_profile_saved_before_anybody_answered_scrolls(self):
        """The setting was once null until a dialog was answered, and
        `conf.json` holds every key: a null reading as off would switch it
        off for exactly the people who never chose."""
        loaded = conf.Settings().parse_obj({"touch_scroll": None})
        self.assertEqual(self._touch(loaded.touch_scroll), "on")

    def test_an_answer_stored_by_that_dialog_still_holds(self):
        loaded = conf.Settings().parse_obj({"touch_scroll": False})
        self.assertEqual(self._touch(loaded.touch_scroll), "off")


if __name__ == "__main__":
    unittest.main()
