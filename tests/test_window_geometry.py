"""The window must not jump when playback starts.

`geometry` reads like a stored value but every VO treats a runtime write as
a resize command: w32_common and x11_common un-maximize the window and force
a reset to the recomputed size, wayland_common calls set_geometry(resize).
So clearing it before each load — which is what the code used to do, to stop
X11 re-applying a stale size on VO reconfig — meant mpv recomputed the size
from whatever it had: the video's native size, or 960x540 while the browser
is idle, that being the dummy size mpv gives a forced window. A maximized
window un-maximized itself and shrank to fit the video, and playing from an
empty browser landed on mpv's default size.

The fix is to arm the *live* size instead of clearing, so X11's re-apply is
a no-op and no VO is ever told to resize. These pin that: what must not be
written, and when.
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
import unittest

sys.argv = [sys.argv[0]]      # importing the shim reaches args.get_args()

from jellyfin_mpv_shim import player as player_module  # noqa: E402
from jellyfin_mpv_shim.player import PlayerManager  # noqa: E402


class _Player:
    """Fake mpv that records every geometry write."""

    def __init__(self, w=1280, h=720, maximized=False, fullscreen=False):
        object.__setattr__(self, "geometry_writes", [])
        object.__setattr__(self, "event_log", [])
        self.osd_width = w
        self.osd_height = h
        self.window_maximized = maximized
        self.fullscreen = fullscreen
        self.force_window = True

    def __setattr__(self, name, value):
        if name == "geometry":
            self.geometry_writes.append(value)
            self.event_log.append(("geometry", value))
        elif name == "force_window":
            self.event_log.append(("force_window", value))
        object.__setattr__(self, name, value)


class _GeometryTest(unittest.TestCase):
    def _pm(self, armed="1280x720", **kw):
        pm = PlayerManager.__new__(PlayerManager)
        pm._player = _Player(**kw)
        del pm._player.event_log[:]   # drop the fake's own construction
        pm._geometry_armed = armed
        pm.mpvtk_active = True
        return pm


class SyncOnPlaybackTest(_GeometryTest):
    """_sync_window_geometry is what runs on every load."""

    def test_geometry_is_never_cleared(self):
        """The clear is the bug: an empty geometry makes the VO recompute
        the window from the video (or mpv's 960x540 idle dummy)."""
        pm = self._pm(armed=None)
        pm._sync_window_geometry()
        self.assertNotIn("", pm._player.geometry_writes)

    def test_an_unchanged_size_is_not_rewritten(self):
        """Playing from the idle browser must not touch the window at all —
        even a same-size write un-maximizes on Windows and X11."""
        pm = self._pm(armed="1280x720", w=1280, h=720)
        pm._sync_window_geometry()
        self.assertEqual(pm._player.geometry_writes, [])

    def test_a_resized_window_re_arms_to_its_live_size(self):
        """X11 re-applies geometry on VO reconfig; the armed value has to be
        the size the user left, or the next file snaps the window back."""
        pm = self._pm(armed="1280x720", w=1600, h=900)
        pm._sync_window_geometry()
        self.assertEqual(pm._player.geometry_writes, ["1600x900"])
        self.assertEqual(pm._geometry_armed, "1600x900")

    def test_a_maximized_window_is_left_alone(self):
        """The reported bug: a maximized window un-maximized itself and fit
        to the video. Writing geometry is what does that, so don't."""
        pm = self._pm(armed="1280x720", w=3840, h=2160, maximized=True)
        pm._sync_window_geometry()
        self.assertEqual(pm._player.geometry_writes, [])
        self.assertEqual(pm._geometry_armed, "1280x720",
                         "the maximized size is not a floating size")

    def test_a_fullscreen_window_is_left_alone(self):
        pm = self._pm(armed="1280x720", w=3840, h=2160, fullscreen=True)
        pm._sync_window_geometry()
        self.assertEqual(pm._player.geometry_writes, [])

    def test_a_torn_down_window_does_not_clobber_the_armed_size(self):
        """osd-width reads 0 while the window is going away."""
        pm = self._pm(armed="1280x720", w=0, h=0)
        pm._sync_window_geometry()
        self.assertEqual(pm._player.geometry_writes, [])
        self.assertEqual(pm._geometry_armed, "1280x720")

    def test_an_unreadable_property_is_survivable(self):
        pm = self._pm()

        class _Dead:
            def __getattr__(self, name):
                raise OSError("mpv is gone")

            def __setattr__(self, name, value):
                raise OSError("mpv is gone")

        pm._player = _Dead()
        pm._sync_window_geometry()   # must not raise on the load path


class SyncOnPictureTest(_GeometryTest):
    """A comic page is a load too, and it was the one load that skipped this.

    `_sync_window_geometry` had exactly one caller -- `_play_media`. But
    `show_picture` also hands mpv a file, which is a VO reconfig, and X11
    re-applies the geometry option on reconfig. So the window jumped back to
    whatever was armed the last time something PLAYED, and the mechanism that
    makes that re-apply a no-op never ran for a picture.

    Reported from the outside as: resize the window by dragging it, then open
    a comic, and it jumps [iw]. That is the precondition -- a WM drag moves
    the window without touching mpv's geometry option, so live size and armed
    value diverge, which is the only state in which the re-apply is visible.
    """

    def _picture_pm(self, **kw):
        pm = self._pm(**kw)
        pm._mpv_alive = True
        pm._video = None
        pm._showing_browse_bg = True
        pm._suspend_shaders_for_still = lambda: None
        pm._player.command = lambda *a, **k: None
        return pm

    def test_showing_a_picture_re_arms_to_the_live_size(self):
        pm = self._picture_pm(armed="1280x720", w=1600, h=900)
        self.assertTrue(pm.show_picture("/tmp/page.png"))
        self.assertEqual(
            pm._geometry_armed, "1600x900",
            "opening a picture left the geometry armed at the size something "
            "else was playing at, so the VO reconfig snaps the window back")

    def test_an_unchanged_size_is_still_not_rewritten(self):
        """The same restraint as the playback path: a redundant write is a
        resize command, and un-maximizes on Windows and X11."""
        pm = self._picture_pm(armed="1280x720", w=1280, h=720)
        self.assertTrue(pm.show_picture("/tmp/page.png"))
        self.assertEqual(pm._player.geometry_writes, [])

    def test_a_fullscreen_window_is_left_alone_for_a_picture_too(self):
        pm = self._picture_pm(armed="1280x720", w=1600, h=900,
                              fullscreen=True)
        self.assertTrue(pm.show_picture("/tmp/page.png"))
        self.assertEqual(pm._player.geometry_writes, [])

    def test_turning_pages_does_not_walk_the_window(self):
        """Every page turn is another `show_picture`, so the sync now runs
        per page. Three turns at a steady size must write nothing at all --
        if the re-arm ever disagreed with what it just wrote, the window
        would creep a little on every page.
        """
        pm = self._picture_pm(armed="1600x900", w=1600, h=900)
        for _ in range(3):
            self.assertTrue(pm.show_picture("/tmp/page.png"))
        self.assertEqual(pm._player.geometry_writes, [])
        self.assertEqual(pm._geometry_armed, "1600x900")

    def test_a_maximized_window_is_left_alone_for_a_picture_too(self):
        pm = self._picture_pm(armed="1280x720", w=1600, h=900,
                              maximized=True)
        self.assertTrue(pm.show_picture("/tmp/page.png"))
        self.assertEqual(pm._player.geometry_writes, [])


class SaveAcrossLaunchesTest(_GeometryTest):
    """`_save_window_geometry`, which every other test in this file stubs
    out and none of them exercises.

    It runs on the shutdown path and is the only thing that carries a window
    size across launches, so a defect here is invisible until the NEXT run --
    the worst place for one, and the reason it is worth pinning rather than
    trusting.
    """

    def _settings(self):
        from jellyfin_mpv_shim.conf import settings

        saved = (settings.remember_window_size, settings.window_width,
                 settings.window_height, settings.window_maximized,
                 settings.save)
        settings.save = lambda *a, **k: None

        def restore():
            (settings.remember_window_size, settings.window_width,
             settings.window_height, settings.window_maximized,
             settings.save) = saved
        self.addCleanup(restore)
        return settings

    def test_the_size_is_remembered(self):
        settings = self._settings()
        settings.remember_window_size = True
        settings.window_width, settings.window_height = 0, 0
        pm = self._pm(w=1600, h=900)
        pm._save_window_geometry()
        self.assertEqual((settings.window_width, settings.window_height),
                         (1600, 900))
        self.assertFalse(settings.window_maximized)

    def test_the_setting_is_honoured(self):
        settings = self._settings()
        settings.remember_window_size = False
        settings.window_width, settings.window_height = 111, 222
        pm = self._pm(w=1600, h=900)
        pm._save_window_geometry()
        self.assertEqual((settings.window_width, settings.window_height),
                         (111, 222),
                         "the size was stored for someone who asked us not to")

    def test_a_maximized_window_stores_the_flag_not_the_big_size(self):
        """Storing the maximized size would make un-maximizing on the next
        launch restore to something nearly full screen -- the window would
        never come back to the size the user actually chose."""
        settings = self._settings()
        settings.remember_window_size = True
        settings.window_width, settings.window_height = 900, 600
        pm = self._pm(w=2560, h=1400, maximized=True)
        pm._save_window_geometry()
        self.assertEqual((settings.window_width, settings.window_height),
                         (900, 600),
                         "the maximized size overwrote the floating one")
        self.assertTrue(settings.window_maximized)

    def test_a_torn_down_window_does_not_store_nonsense(self):
        """osd-width reads 0 while the window is going away, and this runs
        on exactly that path."""
        settings = self._settings()
        settings.remember_window_size = True
        settings.window_width, settings.window_height = 1280, 720
        pm = self._pm(w=0, h=0)
        pm._save_window_geometry()
        self.assertEqual((settings.window_width, settings.window_height),
                         (1280, 720))


class MinimizeOrderTest(_GeometryTest):
    """Releasing force_window destroys the window; the re-arm rides after."""

    def _minimized(self, **kw):
        pm = self._pm(**kw)
        pm.mpvtk_active = False      # what lets force_window=False through
        pm._save_window_geometry = lambda: None
        pm._set_force_window(False)
        return pm

    def test_the_geometry_write_lands_after_the_window_is_gone(self):
        """A write while the window lives clears mpv's own window-maximized
        option, which is the flag that re-maximizes it on the way back."""
        pm = self._minimized(armed="1280x720", w=1600, h=900)
        kinds = [name for name, _v in pm._player.event_log]
        self.assertEqual(kinds, ["force_window", "geometry"])

    def test_the_size_is_read_before_the_window_is_destroyed(self):
        pm = self._minimized(armed="1280x720", w=1600, h=900)
        self.assertEqual(pm._player.geometry_writes, ["1600x900"])

    def test_a_maximized_window_re_opens_at_the_configured_size(self):
        """Nothing to read while maximized, so fall back to settings rather
        than storing full-screen-ish dimensions."""
        for key, value in (("window_width", 1024), ("window_height", 768)):
            real = getattr(player_module.settings, key)
            self.addCleanup(
                lambda k=key, v=real: setattr(player_module.settings, k, v))
            setattr(player_module.settings, key, value)
        pm = self._minimized(armed="1280x720", w=3840, h=2160, maximized=True)
        self.assertEqual(pm._player.geometry_writes, ["1024x768"])


class StartupTest(unittest.TestCase):
    """What mpv is actually constructed with at startup."""

    def _options(self):
        from jellyfin_mpv_shim.mpv_options import build_mpv_options

        return build_mpv_options("default", [], False, False)

    def test_auto_window_resize_is_disabled(self):
        """The other half of the fix: without it mpv resizes the window to
        each video's native size on reconfig, whatever geometry says."""
        self.assertIs(self._options()["auto_window_resize"], False)

    def test_a_geometry_is_always_armed(self):
        """_rearm_window_geometry compares against the armed value to skip
        redundant writes, so startup has to set one."""
        self.assertRegex(self._options()["geometry"], r"^\d+x\d+$")

    def test_the_armed_value_is_tracked_from_startup(self):
        """_geometry_armed must be seeded from the option actually passed;
        starting it out wrong would let a redundant resize through."""
        import inspect

        self.assertIn('self._geometry_armed = mpv_options["geometry"]',
                      inspect.getsource(PlayerManager))


class WindowMixinIsWiredInTest(unittest.TestCase):
    """Window ownership, geometry and fullscreen live in ``WindowMixin``.

    The tests above drive them through PlayerManager, so they would all still
    pass if the inheritance went away and the window handling went with it.
    """

    def test_the_player_inherits_it_and_the_methods_resolve_to_it(self):
        from jellyfin_mpv_shim.player_window import WindowMixin

        self.assertTrue(issubclass(PlayerManager, WindowMixin))
        for name in ("set_browse_window", "browse_yield", "force_window",
                     "raise_window", "set_fullscreen", "toggle_fullscreen",
                     "apply_browser_fullscreen",
                     "_apply_browse_fullscreen",
                     "_sync_window_geometry", "_rearm_window_geometry",
                     "_save_window_geometry", "_set_force_window",
                     "_reopen_window_size"):
            self.assertIs(getattr(PlayerManager, name),
                          getattr(WindowMixin, name),
                          "%s is no longer the mixin's" % name)

    def test_fullscreen_keeps_the_transport_lock(self):
        """The odd one out: everything else here is unsynchronized, but
        fullscreen has always run under _lock and callers rely on it."""
        import inspect

        from jellyfin_mpv_shim.player_window import WindowMixin

        for name in ("set_fullscreen", "toggle_fullscreen"):
            self.assertIn('synchronous("_lock")',
                          inspect.getsource(getattr(WindowMixin, name)),
                          "%s lost its lock" % name)

    def test_importing_it_pulls_in_neither_player_nor_a_backend(self):
        # Same guard as player_audio / player_reporting: _mpv_errors and
        # win_utils are read per call so the integration harness's fake-mpv
        # swap keeps working.
        import subprocess
        import sys

        code = ("import sys; sys.argv=[sys.argv[0]];"
                "import jellyfin_mpv_shim.player_window;"
                "bad=[m for m in ('jellyfin_mpv_shim.player','mpv',"
                "'python_mpv_jsonipc') if m in sys.modules];"
                "print(','.join(bad))")
        out = subprocess.run([sys.executable, "-c", code],
                             capture_output=True, text=True, timeout=120)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(out.stdout.strip(), "",
                         "player_window captured the backend at import time")


class PictureViewHandoffTest(unittest.TestCase):
    """``keepaspect`` belongs to the window, not to the comic page.

    ``_release_page_grabs`` calls ``reset_picture_view`` on *every* browse ->
    video handoff, through ``run_action`` — which defers to the action thread
    whenever the player lock is busy, and it is busy for the whole of a
    playback start. ``browse_yield`` is a direct call. So the two arrive in
    whichever order the lock decides, and when the reset landed second every
    film played stretched to the window, with no comic anywhere in the
    session.

    Asserted as the two interleavings rather than as "the guard is there":
    the bug was never in one of the calls, it was in them disagreeing.
    """

    def _pm(self, video=None, loading=False):
        pm = PlayerManager.__new__(PlayerManager)
        pm._player = _Player()
        pm._mpv_alive = True
        pm._video = video
        pm._loading = loading
        pm.mpvtk_active = True
        pm._showing_browse_bg = False
        pm.fullscreen_disable = False
        pm._player.keepaspect = False      # the browse window's state
        return pm

    def test_a_reset_that_lands_after_the_yield_leaves_video_unstretched(self):
        pm = self._pm(video=object())
        pm.browse_yield()
        pm.reset_picture_view()            # the deferred one, arriving late
        self.assertTrue(pm._player.keepaspect)

    def test_a_reset_that_lands_before_the_yield_leaves_video_unstretched(self):
        pm = self._pm(video=object())
        pm.reset_picture_view()
        pm.browse_yield()
        self.assertTrue(pm._player.keepaspect)

    def test_a_reset_during_a_start_does_not_touch_the_window(self):
        """_video is not assigned until the open succeeds, so the obvious
        test says "nothing is playing" through the whole of a load."""
        pm = self._pm(video=None, loading=True)
        pm.browse_yield()
        pm.reset_picture_view()
        self.assertTrue(pm._player.keepaspect)

    def test_the_zoom_and_the_pan_are_reset_whatever_is_playing(self):
        """The reason this is not simply guarded like clear_picture: the
        film that follows a comic inherits its zoom."""
        pm = self._pm(video=object())
        pm._player.video_zoom = 2.67
        pm._player.video_pan_x = 0.3
        pm._player.video_pan_y = -0.4
        pm.reset_picture_view()
        self.assertEqual(pm._player.video_zoom, 0.0)
        self.assertEqual(pm._player.video_pan_x, 0.0)
        self.assertEqual(pm._player.video_pan_y, 0.0)

    def test_with_nothing_playing_the_library_window_resizes_freely(self):
        """A comic that closes with nothing playing must put the free-
        resizing browse window back, or the next resize snaps to the shape
        of the page that just left."""
        pm = self._pm(video=None)
        pm._player.keepaspect = True       # show_picture borrowed it
        pm.reset_picture_view()
        self.assertFalse(pm._player.keepaspect)


class BackgroundHandoffTest(unittest.TestCase):
    """``browse_yield`` gives video the background this mpv started with.

    The browse window paints ``background``/``background-color`` with the
    UI's colour, and both are global options that outlive the file change,
    so the yield has to put something back. It used to be mpv's defaults,
    which replaced the user's own ``mpv.conf`` values on every play -- with
    ``mpv_ext_no_ovr`` on, where those values are deliberately theirs (#886).
    """

    def _pm(self, background="tiles", background_color="#000000"):
        pm = PlayerManager.__new__(PlayerManager)
        pm._player = _Player()
        pm._player.background = background
        pm._player.background_color = background_color
        pm._mpv_alive = True
        pm._video = object()
        pm._loading = False
        pm.mpvtk_active = True
        pm._showing_browse_bg = False
        pm.fullscreen_disable = True
        pm._snapshot_background_pristine()     # what _init_mpv does
        return pm

    def _browse(self, pm):
        # The two writes set_browse_window makes.
        pm._player.background = "color"
        pm._player.background_color = "#141414"

    def test_the_users_own_background_survives_repeated_handoffs(self):
        pm = self._pm(background="color", background_color="#FE000000")
        seen = []
        for _ in range(3):
            self._browse(pm)
            pm.browse_yield()
            seen.append((pm._player.background,
                         pm._player.background_color))
        self.assertEqual(seen, [("color", "#FE000000")] * 3)

    def test_mpvs_defaults_still_come_back_by_default(self):
        pm = self._pm()
        self._browse(pm)
        pm.browse_yield()
        self.assertEqual(pm._player.background, "tiles")
        self.assertEqual(pm._player.background_color, "#000000")

    def test_without_a_snapshot_the_yield_falls_back_to_mpvs_defaults(self):
        pm = self._pm()
        pm._background_pristine = {}           # this mpv could not report
        self._browse(pm)
        pm.browse_yield()
        self.assertEqual(pm._player.background, "tiles")
        self.assertEqual(pm._player.background_color, "#000000")


if __name__ == "__main__":
    unittest.main()
