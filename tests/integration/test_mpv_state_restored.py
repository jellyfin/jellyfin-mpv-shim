"""Play media, do things to it, and put mpv back the way it came in.

**One test shape for a whole class of bug.** mpv is not re-created between
items or between UI modes, so every feature that writes a property is
borrowing something the next feature will inherit. This session found six of
those one at a time -- `image_display_duration`, `keepaspect`, `video-zoom`,
`loop-file`, `background-color`, the geometry option -- each caught by a test
written after somebody noticed the symptom. That does not scale, and it
cannot catch the seventh.

So this asserts the *property* instead of the instances: **after a feature
has had its turn and the library is back, mpv looks the way it did before.**
A new leak fails here without anybody predicting it, which is the whole
point. `ALLOWED` below is the executable form of the "deliberately global"
list -- every entry is a decision with a reason attached, and adding one is
how you say a difference is intended rather than accidental.

**What it cannot see.** It compares PROPERTIES, so a feature that leaves a
*file* loaded rather than a property set is outside its reach -- measured, a
`clear_picture` that returns without taking the page down passes here,
because `on_browse_enter` re-asserts the same window properties on the way
in. `tests/e2e/test_comic_reader.py:_loaded_path` is what covers that half.
Nor does it see anything written outside a property: an input section, an
overlay slot, the stats OSD (`_stats_shown` is a Python flag with no mpv
property behind it -- see `test_picture_options.py`).

Against the FakeMPV rather than a real one: what is under test is what the
SHIM writes, and the fake records exactly that. A real mpv also changes
properties on its own (a VO reconfig, a codec's answer), which would make
the comparison noisy about things nobody wrote.
"""

import contextlib
import os
import sys
import threading
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.dirname(
    os.path.dirname(os.path.abspath(__file__)))))

import _harness as h  # noqa: E402

player_module = h.import_player_with_fake_mpv()

from test_picture_options import _Base, make_video  # noqa: E402


#: Properties that legitimately differ after a round trip, each with the
#: reason. **This is the list to read before "fixing" a diff**: an entry here
#: is a decision somebody made, and several of them are fixes for bugs that
#: a naive restore would re-create.
ALLOWED = {
    # Ratified: a viewer who slows an episode down means the next episode
    # too, so the queue advancing must not fight the choice [iw]. Pinned by
    # tests/e2e/test_type_seams.py.
    "speed": "per session by design, not per item",
    # The title of what is playing, cleared on the way back to the library
    # by `clear_media_title` -- but only once something HAS played, so it is
    # not equal to its pristine value mid-scenario.
    "force_media_title": "cleared by clear_media_title, asserted separately",
    # Written for every item from the user's settings; identical across a
    # round trip only by coincidence of the defaults.
    "deinterlace": "written per item from the setting",
    "hwdec": "written per item, and pinned by the shader-pack tests",
    # The queue's end-of-file behaviour, owned by `upd_player_hide`.
    "keep_open": "owned by the queue, not by the window",
    # Bookkeeping the fake exposes that mpv would not.
    "playback_abort": "the fake's idle flag",
    # A still opened on its own is HELD, deliberately -- "clicking one
    # picture means show me this" -- and `_play_media` unpauses for the next
    # item that is not a still. Pinned by
    # tests/e2e/test_photos.py:test_one_photo_opened_on_its_own_is_held.
    "pause": "a still is held on purpose; the next item unpauses",
    # Reported BY mpv rather than written by the shim: the fake's
    # `fire_property` answers the duration wait, and nothing clears it.
    "duration": "mpv reports it; the shim never writes it",
    # `_sync_window_geometry` arms the option at the window's live size, on
    # purpose and permanently: clearing it is what made the window jump.
    # See tests/test_window_geometry.py.
    "geometry": "armed at the live size deliberately, and kept",
}


class RestoresMpvStateTest(_Base):
    """Each scenario: snapshot, do the thing, come back, compare."""

    def _baseline(self):
        """Snapshot **the library**, not a pristine player.

        The round trip is library -> feature -> library, and arriving at the
        library legitimately paints the browse window (`force_window`, the
        background, the endless still). Comparing against a never-used player
        would report all of that as drift and drown the leak this is for --
        measured, it did.
        """
        self._return_to_the_library()
        return self._snapshot()

    def _snapshot(self):
        """Every public property the fake is holding.

        Read off `__dict__` rather than a hand-listed set, deliberately: a
        property nobody thought to list is exactly the one a new feature
        will leak, and a hand-written list can only ever catch what its
        author already suspected.
        """
        return {k: v for k, v in self.pm._player.__dict__.items()
                if not k.startswith("_") and not callable(v)
                and k not in ("init_options",)}

    def _return_to_the_library(self):
        """Everything the browser does on its way back in, and **nothing the
        scenario does for it**.

        The picture teardown is here rather than in `_show_a_page` on
        purpose. A scenario that cleaned up after itself would be supplying
        the very calls whose absence is the bug -- the mistake this file is
        for. So the two halves are split the way the app splits them: a
        scenario does the FEATURE, this does the RETURN, and it calls what
        `pages/comic.py` and `_release_page_grabs` call, through the gateway
        rather than the player, so a gateway that stopped forwarding is
        caught too.
        """
        from jellyfin_mpv_shim.mpvtk_browser.gateway.picture import (
            PictureMixin)
        from jellyfin_mpv_shim.mpvtk_browser.gateway.playback import (
            PlaybackMixin)

        with mock.patch("jellyfin_mpv_shim.player.playerManager", self.pm):
            picture = PictureMixin()
            picture._act = lambda fn: fn(self.pm)
            picture.clear_picture()
            picture.reset_picture_view()
            PlaybackMixin().on_browse_enter()

    def _assert_restored(self, before, what):
        after = self._snapshot()
        drift = {k: (before.get(k, "<absent>"), after[k])
                 for k in after
                 if k not in ALLOWED and after[k] != before.get(k, "<absent>")}
        self.assertEqual(
            drift, {},
            "%s left mpv changed after the library came back. Each entry is "
            "property: (before, after). Either the feature should put it "
            "back, or it belongs in ALLOWED with the reason why not." % what)

    # -- the scenarios -----------------------------------------------------

    def _play_item(self, media_type="Video", is_photo=False):
        """`_Base.play()` with the item TYPE varied, because most of what
        leaks is written on a branch keyed to it -- the photo duration, the
        audio loop, the audio volume bucket.

        Its own copy of the duration-answering dance rather than a parameter
        on the shared helper: that helper is used by 37 tests in the module
        it lives in, and widening it for one caller is how a fixture starts
        drifting from what those tests think it does.
        """
        from test_picture_options import make_video

        video = make_video()
        video.item = {"MediaType": media_type, "Type": media_type}
        video.is_photo = is_photo
        done = threading.Event()

        def answer():
            while not done.wait(0.02):
                try:
                    self.pm._player.fire_property("duration", 100.0)
                except Exception:
                    return

        thread = threading.Thread(target=answer, daemon=True)
        thread.start()
        self.addCleanup(done.set)
        try:
            with mock.patch.object(player_module.settings,
                                   "playback_timeout", 2):
                self.pm._play_media(video, "http://example.invalid/s.mkv",
                                    is_initial_play=True)
        finally:
            done.set()
            thread.join(timeout=1)
        self.assertIs(self.pm._video, video,
                      "the start did not complete, so this scenario is "
                      "measuring a failed load")
        return video

    @contextlib.contextmanager
    def _player_busy(self):
        """Hold `_lock` the way a playback start holds it.

        The real thing is `_play_media` waiting on `duration`, which this
        module already drives elsewhere; what the ordering needs is only
        that `run_action` finds the lock taken, so this borrows it directly
        rather than staging a second load whose timing it would then have to
        control.
        """
        held = threading.Event()
        release = threading.Event()

        def hold():
            with self.pm._lock:
                held.set()
                release.wait(10)

        thread = threading.Thread(target=hold, daemon=True)
        thread.start()
        self.assertTrue(held.wait(5), "could not take the player lock")
        try:
            yield
        finally:
            release.set()
            thread.join(timeout=5)

    def _show_a_page(self, zoom=None):
        """A comic page: `show_picture` loads it straight into the VO, which
        is a path `_play_media` never runs, so nothing it writes is undone by
        the next item."""
        self.assertTrue(self.pm.show_picture("/tmp/page.png"))
        if zoom is not None:
            self.pm.set_picture_view(zoom=zoom, pan_x=0.2, pan_y=-0.3)

    def test_playing_an_item_and_coming_back(self):
        """The baseline round trip. If this drifts, every scenario below is
        measuring that drift as well as its own."""
        before = self._baseline()
        self.play()
        self._return_to_the_library()
        self._assert_restored(before, "playing one item")

    def test_the_gear_menus_aspect_override(self):
        """The HUD's Aspect Ratio control, which corrects a badly flagged
        file -- a per-item judgement if ever there was one."""
        from jellyfin_mpv_shim.mpvtk_browser.gateway.hud import HudMixin

        before = self._baseline()
        self.play()
        with mock.patch("jellyfin_mpv_shim.player.playerManager", self.pm):
            HudMixin().set_aspect("4:3")
        self._return_to_the_library()
        self._assert_restored(before, "forcing a 4:3 aspect from the gear "
                                      "menu")

    def test_a_force_deferred_by_a_busy_player_does_not_outlive_the_door(self):
        """The gear menu pressed while a playback start holds the lock.

        `run_action` defers only when `_lock` is contended, and a start holds
        it for up to `playback_timeout` -- so the press is still on
        `evt_queue` when the viewer gives up and goes back. The door clears
        an override that has not been set yet, and the drain then installs
        the force onto the library, where the gear menu that would undo it
        is not reachable. Both gear-menu forces take this route, so both are
        asserted here rather than one standing in for the rule.
        """
        from jellyfin_mpv_shim.mpvtk_browser.gateway.hud import HudMixin

        before = self._baseline()
        self.play()
        with self._player_busy():
            with mock.patch("jellyfin_mpv_shim.player.playerManager",
                            self.pm):
                hud = HudMixin()
                hud.set_aspect("4:3")
                hud.toggle_deinterlace()
            self.assertFalse(
                self.pm.evt_queue.empty(),
                "nothing was deferred, so this is not exercising the "
                "ordering it is named after -- the lock was free")
        self._return_to_the_library()
        # What the action thread does with what the HUD left behind.
        self.pm.update()
        self._assert_restored(before, "a gear-menu force deferred past the "
                                      "door")

    def test_a_configured_aspect_survives_a_session_that_never_forces_one(
            self):
        """Somebody whose own `mpv.conf` carries `video-aspect-override`.

        There is no aspect SETTING, so a value at that property can only be
        theirs. Writing a default at every item, and again on the way out,
        is this client overriding a config it was never asked about -- the
        rule `_render_written` is there to state, at a property that is not
        one of its own.
        """
        self._return_to_the_library()
        self.pm._player.video_aspect_override = 2.35
        before = self._snapshot()
        self.play()
        self._return_to_the_library()
        self._assert_restored(before, "playing under a configured aspect")

    def test_clearing_a_force_hands_back_the_configured_value(self):
        """...and once we HAVE written, -1 is still not what to put back.

        The distinction the branch could not make: `None` meant both "mpv's
        own answer" and "auto", so the way out of a force was a guess that
        happened to be right only for a default mpv.
        """
        from jellyfin_mpv_shim.mpvtk_browser.gateway.hud import HudMixin

        self._return_to_the_library()
        self.pm._player.video_aspect_override = 2.35
        before = self._snapshot()
        self.play()
        with mock.patch("jellyfin_mpv_shim.player.playerManager", self.pm):
            HudMixin().set_aspect("4:3")
        self._return_to_the_library()
        self._assert_restored(before, "forcing 4:3 over a configured aspect")

    def test_the_gear_menus_deinterlace_force(self):
        """The sibling control that got this right, as the contrast: it has
        an override flag, a per-item re-write and two clear doors."""
        before = self._baseline()
        self.play()
        self.pm.set_deinterlace(True)
        self._return_to_the_library()
        self._assert_restored(before, "forcing deinterlace from the gear "
                                      "menu")

    # -- the less-used corners, which is where this pays ------------------

    def test_reading_a_comic_and_coming_back(self):
        """`show_picture` borrows four properties at once -- `keepaspect`,
        `image_display_duration`, `keep_open` and the shader profile -- and
        it is the one load that does not go through `_play_media`, so
        nothing rewrites them for the next item."""
        before = self._baseline()
        self._show_a_page()
        self._return_to_the_library()
        self._assert_restored(before, "reading a comic")

    def test_a_comic_zoomed_and_panned(self):
        """The reading modes write `video-zoom` and `video-pan-*`, which are
        global. This is the leak that made every film after a comic play
        zoomed."""
        before = self._baseline()
        self._show_a_page(zoom=1.25)
        self._return_to_the_library()
        self._assert_restored(before, "zooming and panning a comic page")

    def test_a_comic_opened_while_music_plays(self):
        """The two features together, now that a page stops the track. Both
        halves write mpv, and the stop happens between them."""
        before = self._baseline()
        self._play_item("Audio")
        self._show_a_page(zoom=1.25)
        self._return_to_the_library()
        self._assert_restored(before, "opening a comic over music")

    def test_music_played_on_repeat_one(self):
        """`loop-file` is a music feature and a global option."""
        before = self._baseline()
        self._play_item("Audio")
        self.pm.set_repeat("one")
        self.pm.set_repeat("none")
        self._return_to_the_library()
        self._assert_restored(before, "playing a track on repeat-one")

    def test_music_muted_from_the_now_playing_bar(self):
        before = self._baseline()
        self._play_item("Audio")
        self.pm.set_mute(True)
        self.pm.set_mute(False)
        self._return_to_the_library()
        self._assert_restored(before, "muting a track")

    def test_a_photo_viewed_and_left(self):
        """A still sets `image_display_duration` on a branch of its own."""
        before = self._baseline()
        self._play_item("Photo", is_photo=True)
        self._return_to_the_library()
        self._assert_restored(before, "viewing a photo")

    def test_fullscreen_toggled_during_playback(self):
        before = self._baseline()
        self.play()
        self.pm.set_fullscreen(True)
        self.pm.set_fullscreen(False)
        self._return_to_the_library()
        self._assert_restored(before, "toggling fullscreen during playback")



class FillToTheWindowTest(_Base):
    """#853: the gear menu's Zoom to fill (``panscan``) and Stretch to fill
    (``video-aspect-override`` at the window's ratio). Owned like the aspect
    force beside them: the session keeps it across queue items, and the
    way back to the library, a minimize and a picture each hand back what
    mpv held before (plan 2026-11-21-mpv-ownership-refactor, L19/L26)."""

    _baseline = RestoresMpvStateTest._baseline
    _snapshot = RestoresMpvStateTest._snapshot
    _return_to_the_library = RestoresMpvStateTest._return_to_the_library
    _assert_restored = RestoresMpvStateTest._assert_restored

    def setUp(self):
        super().setUp()
        patch = mock.patch("jellyfin_mpv_shim.player.playerManager", self.pm)
        patch.start()
        self.addCleanup(patch.stop)
        # mpv's own; the fake does not report it unless told.
        self.pm._player.osd_dimensions = {"w": 1600, "h": 400}

    def fill(self, kind):
        from jellyfin_mpv_shim.mpvtk_browser.gateway.hud import HudMixin

        hud = HudMixin()
        hud._act = lambda fn: fn(self.pm)
        hud.set_fill(kind)
        return hud

    def test_zoom_crops_and_lasts_the_session(self):
        self.play()
        hud = self.fill("zoom")
        self.assertEqual(1.0, self.pm._player.panscan)
        self.assertEqual("zoom", hud.get_fill())
        self.play()                         # the next episode
        self.assertEqual(1.0, self.pm._player.panscan)
        self.assertEqual(2, self.pm.journal.count("mpv.set:panscan=1.0"),
                         "not re-asserted for the next item")

    def test_stretch_takes_the_windows_shape(self):
        self.play()
        hud = self.fill("stretch")
        self.assertAlmostEqual(4.0, float(
            self.pm._player.video_aspect_override), places=3)
        self.assertEqual("stretch", hud.get_fill())
        self.fill("zoom")                   # one or the other, never both
        self.assertEqual(-1.0, float(self.pm._player.video_aspect_override))

    def test_a_ratio_row_replaces_a_fill(self):
        self.play()
        hud = self.fill("zoom")
        hud.set_aspect("4:3")
        self.assertIsNone(hud.get_fill())
        self.assertNotEqual(1.0, self.pm._player.panscan)

    def test_each_way_out_hands_back_what_mpv_held(self):
        from jellyfin_mpv_shim.mpvtk_browser.gateway.playback import (
            PlaybackMixin)

        def photo():
            video = make_video()
            video.is_photo = True
            done = threading.Event()

            def answer():
                while not done.wait(0.02):
                    self.pm._player.fire_property("duration", 5.0)

            threading.Thread(target=answer, daemon=True).start()
            try:
                with mock.patch.object(player_module.settings,
                                       "playback_timeout", 2):
                    self.pm._play_media(video, "http://x.invalid/p.jpg",
                                        is_initial_play=True)
            finally:
                done.set()

        def picture():
            self.pm.stop()
            self.assertTrue(self.pm.show_picture("/x.invalid/page.png"))

        doors = {"the library": lambda: PlaybackMixin().on_browse_enter(),
                 "a minimize": lambda: PlaybackMixin().on_minimize(),
                 "a comic page": picture,
                 "a photo in the queue": photo}
        for door, go in doors.items():
            for kind in ("zoom", "stretch"):
                with self.subTest(door=door, fill=kind):
                    self.pm._player.panscan = 0.25          # the user's own
                    self.pm._player.video_aspect_override = 2.35
                    self.pm.mpvtk_active = True
                    self.play()
                    self.fill(kind)
                    go()
                    self.assertEqual(0.25, self.pm._player.panscan)
                    self.assertEqual(2.35, float(
                        self.pm._player.video_aspect_override))
                    self.assertIsNone(self.pm._fill)

    def test_what_the_user_sets_after_a_fill_stays(self):
        """The value was handed back on the first way to the library, and
        then again on every later one, over whatever the user had set."""
        from jellyfin_mpv_shim.mpvtk_browser.gateway.playback import (
            PlaybackMixin)

        self.pm.mpvtk_active = True
        self.play()
        self.fill("stretch")
        self.fill("zoom")
        PlaybackMixin().on_browse_enter()
        self.pm._player.panscan = 0.5
        self.pm._player.video_aspect_override = 1.85
        for _ in range(3):
            self.play()
            PlaybackMixin().on_browse_enter()
            self.assertEqual(0.5, self.pm._player.panscan)
            self.assertEqual(1.85, float(
                self.pm._player.video_aspect_override))

    def bound(self):
        """The player's own observers, which `build_player` leaves out."""
        self.pm._bind_mpv_handlers()

    def resize(self, w, h_):
        """mpv reporting a window size, and the pump that answers it."""
        self.pm._player.fire_property("osd-dimensions", {"w": w, "h": h_})
        self.pm.update()

    def aspect_writes(self):
        return self.pm.journal.count("mpv.set:video_aspect_override")

    def test_stretch_follows_the_window(self):
        self.bound()
        self.play()
        self.fill("stretch")
        for w, h_ in ((800, 400), (400, 400), (1920, 1080)):
            self.resize(w, h_)
            self.assertAlmostEqual(w / h_, float(
                self.pm._player.video_aspect_override))
        writes = self.aspect_writes()
        for _ in range(3):
            self.resize(1920, 1080)
            self.resize(3840, 2160)         # the same shape, larger
        self.assertEqual(writes, self.aspect_writes(),
                         "written again with the shape unchanged")

    def test_a_resize_is_nothing_to_the_other_modes(self):
        self.bound()
        self.play()
        for kind in (None, "zoom"):
            self.fill(kind)
            writes = self.aspect_writes()
            for w in (800, 900, 1000):
                self.resize(w, 400)
            self.assertEqual(writes, self.aspect_writes(), kind)

    def test_a_video_on_its_side_takes_the_inverse(self):
        """Known only once the file is open, so it corrects what the next
        item was started with -- in both directions."""
        self.bound()
        self.play()
        self.fill("stretch")
        for rotate, want in ((90, 0.25), (0, 4.0), (270, 0.25), (180, 4.0)):
            self.play()
            self.pm._player.raw_properties["video-params/rotate"] = rotate
            for observer in self.pm._player._property_observers[
                    "video-params/rotate"]:
                observer("video-params/rotate", rotate)
            self.pm.update()
            self.assertAlmostEqual(want, float(
                self.pm._player.video_aspect_override), msg=rotate)

    def test_a_resize_queued_as_the_library_returns_forces_nothing(self):
        from jellyfin_mpv_shim.mpvtk_browser.gateway.playback import (
            PlaybackMixin)

        self.bound()
        self.pm.mpvtk_active = True
        self.play()
        self.fill("stretch")
        self.pm._player.fire_property("osd-dimensions", {"w": 800, "h": 400})
        PlaybackMixin().on_browse_enter()
        for _ in range(3):
            self.pm.update()
        self.assertEqual(-1.0, float(self.pm._player.video_aspect_override))
        self.assertIsNone(self.pm._aspect_override)

    def test_the_library_returning_during_a_write_wins(self):
        """That way out runs on the browser's thread and does not wait for
        the player's lock, so it can land inside any of these."""
        self.bound()
        self.pm.mpvtk_active = True
        player = type(self.pm._player)
        write = player.__setattr__
        doors = {
            "stretch chosen": (None, lambda: self.fill("stretch")),
            "a refit": ("stretch", lambda: self.resize(800 + 100 * round_, 400)),
            "the next film, stretched": ("stretch", self.play),
            "zoom chosen": (None, lambda: self.fill("zoom")),
            "the next film, zoomed": ("zoom", self.play),
            "a ratio row": (None, lambda: self.pm.set_aspect("16:9")),
            "the next film, with a ratio": ("16:9", self.play),
        }
        for round_ in range(3):
            for door, (before, go) in doors.items():
                with self.subTest(door=door, round=round_):
                    self.pm.clear_aspect_override()
                    self.pm._player.panscan = 0.25          # the user's own
                    self.pm._player.video_aspect_override = 2.35
                    self.play()
                    if before == "16:9":
                        self.pm.set_aspect(before)
                    elif before:
                        self.fill(before)
                    back = threading.Thread(
                        target=self.pm.clear_aspect_override, daemon=True)

                    def set_(mpv, name, value):
                        if name in ("panscan", "video_aspect_override") \
                                and back.ident is None:
                            back.start()
                            back.join(0.2)
                        write(mpv, name, value)

                    with mock.patch.object(player, "__setattr__", set_):
                        go()
                    self.assertIsNotNone(back.ident, "the premise")
                    back.join(5)
                    self.assertFalse(back.is_alive())
                    self.assertEqual(0.25, self.pm._player.panscan)
                    self.assertEqual(2.35, float(
                        self.pm._player.video_aspect_override))
                    self.assertIsNone(self.pm._aspect_override)
                    self.assertIsNone(self.pm._fill)

    def test_nor_does_one_that_returns_while_the_window_is_measured(self):
        self.bound()
        self.play()
        read = self.pm._mpv_property

        def rotate(name):
            self.pm.clear_aspect_override()
            return read(name)

        for width in (800, 900, 1000):
            self.fill("stretch")
            with mock.patch.object(self.pm, "_mpv_property", rotate):
                self.resize(width, 400)
            self.assertEqual(-1.0, float(
                self.pm._player.video_aspect_override))
            self.assertIsNone(self.pm._aspect_override)

    def test_the_way_to_the_library_does_not_wait_for_a_playback_start(self):
        """Which holds the player's lock for all of it."""
        self.play()
        self.fill("stretch")
        held, go = threading.Event(), threading.Event()

        def start():
            with self.pm._lock:
                held.set()
                go.wait(5)

        starting = threading.Thread(target=start, daemon=True)
        starting.start()
        self.assertTrue(held.wait(5))
        back = threading.Thread(target=self.pm.clear_aspect_override,
                                daemon=True)
        back.start()
        back.join(2)
        waited = back.is_alive()
        go.set()
        starting.join(5)
        self.assertFalse(waited)
        self.assertEqual(-1.0, float(self.pm._player.video_aspect_override))

    def test_an_mpv_that_is_gone_is_dealt_with_outside_the_small_lock(self):
        """Dealing with it takes the player's lock, and whoever holds that
        may be about to write."""
        self.play()
        self.fill("stretch")
        player = type(self.pm._player)
        write, dealing = player.__setattr__, threading.Event()

        def gone(mpv, name, value):
            if name == "video_aspect_override":
                raise BrokenPipeError()
            write(mpv, name, value)

        def deal():
            dealing.set()
            with self.pm._lock:
                pass

        with mock.patch.object(player, "__setattr__", gone), \
                mock.patch.object(self.pm, "_handle_mpv_disconnect", deal), \
                self.pm._lock:
            back = threading.Thread(target=self.pm.clear_aspect_override,
                                    daemon=True)
            back.start()
            self.assertTrue(dealing.wait(5))
            free = self.pm._picture_lock.acquire(timeout=1)
            if free:
                self.pm._picture_lock.release()
        back.join(5)
        self.assertTrue(free)
        self.assertFalse(back.is_alive())

    def test_a_session_that_fills_leaves_mpv_as_it_found_it(self):
        before = self._baseline()
        self.play()
        self.fill("zoom")
        self.play()
        self.fill("stretch")
        self._return_to_the_library()
        self._assert_restored(before, "zoom then stretch to fill")


if __name__ == "__main__":
    unittest.main()
