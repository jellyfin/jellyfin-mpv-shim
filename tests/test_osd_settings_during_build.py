"""Closing the OSD menu must hand back the user's OSD settings, not ours.

`OSDMenu.__init__` records `get_osd_settings()` as the values `hide_menu`
restores. The menu is constructed inside `_init_mpv`, before `_publish_mpv`
sets `_mpv_alive` -- and `get_osd_settings` answered a not-yet-alive player
with its hardcoded defaults without asking mpv. So the first time the menu
was closed, `osd-font-size` went to 55 (and `osd-back-color` to #C8000000)
over whatever the user's mpv.conf says, for as long as that mpv lived: every
"Seeking", track-change and volume message drawn at the wrong size.
"""

# Run as a script, this is what puts the repo root on sys.path -- without
# it `jellyfin_mpv_shim` resolves to whatever is pip-installed. A no-op
# under `discover`; tests/test_module_paths.py is the guard.
if __name__ == "__main__":
    import os
    import sys

    sys.path.insert(0, os.path.dirname(
        os.path.dirname(os.path.abspath(__file__))))

import sys
import types
import unittest

sys.argv = [sys.argv[0]]

from jellyfin_mpv_shim.player import PlayerManager  # noqa: E402


def _manager(building):
    return types.SimpleNamespace(
        _mpv_alive=False,
        _mpv_building=building,
        _default_osd_back_color=PlayerManager._default_osd_back_color,
        _default_osd_font_size=PlayerManager._default_osd_font_size,
    )


class OsdSettingsOfTheMpvBeingBuiltTest(unittest.TestCase):

    def test_the_handle_being_built_is_asked(self):
        mpv = types.SimpleNamespace(
            osd_back_color="#00000000", osd_font_size=20,
            osd_border_style="outline-and-shadow")
        self.assertEqual(
            PlayerManager.get_osd_settings(_manager(mpv)),
            ("#00000000", 20, "outline-and-shadow"),
            "the OSD menu would record the hardcoded defaults as the "
            "user's settings and restore those when it closes")

    def test_a_missing_border_style_is_tolerated(self):
        mpv = types.SimpleNamespace(osd_back_color="#00000000",
                                    osd_font_size=20)
        self.assertEqual(
            PlayerManager.get_osd_settings(_manager(mpv)),
            ("#00000000", 20, None))

    def test_a_handle_that_cannot_answer_falls_back_to_the_defaults(self):
        self.assertEqual(
            PlayerManager.get_osd_settings(_manager(types.SimpleNamespace())),
            ("#C8000000", 55, None))

    def test_no_mpv_at_all_is_still_the_defaults(self):
        """The control: nothing to ask, so the old answer stands."""
        self.assertEqual(
            PlayerManager.get_osd_settings(_manager(None)),
            ("#C8000000", 55, None))


if __name__ == "__main__":
    unittest.main()
