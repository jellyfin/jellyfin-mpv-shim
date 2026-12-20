"""The seam between the browser and playback.

The playback HUD, the now-playing bar, the queue, and SyncPlay's effect on
them. What the browser does when video takes the window and gives it back.
"""

# Run as a script, this is what puts the repo root on sys.path -- without
# it `jellyfin_mpv_shim` resolves to whatever is pip-installed. A no-op
# under `discover`; tests/test_module_paths.py is the guard.
if __name__ == "__main__":
    import os
    import sys

    sys.path.insert(0, os.path.dirname(
        os.path.dirname(os.path.abspath(__file__))))

import unittest
import threading
import time
from jellyfin_mpv_shim.mpvtk.layout import layout
from jellyfin_mpv_shim.mpvtk_browser.app import MpvtkBrowser

from tests._shell_harness import (
    FakeController,
    FakeSource,
    HudController,
    StubHudApp,
    _SyncPool,
    build_scene,
    editor_page,
    ids,
    types,
)


class TestPlaybackHudLayout(unittest.TestCase):
    """Viewport tiers + chapter slits of the playback HUD bar (hud.py),
    laid out headlessly. The lifecycle itself is covered on a real mpv
    in tests/integration/test_mpvtk_hud.py."""

    def _browser(self):
        ctl = HudController()
        b = MpvtkBrowser(app=None, source=FakeSource(), controller=ctl)
        b._browsing = False
        b.hud.shown = True
        b.hud.state = {"stopped": False, "is_audio": False,
                        "title": "Movie", "position": 50.0,
                        "duration": 100.0, "paused": False}
        return b, ctl

    def test_the_seek_bar_steps_in_seconds_and_live_tv_does_not(self):
        """#881: the seek bar carries a step schedule in seconds; a bar
        whose duration is unknown (live TV, max floored at 1.0) keeps the
        toolkit's 5% step, as does every other slider."""
        from jellyfin_mpv_shim.mpvtk_browser import hud

        b, _ctl = self._browser()
        nodes, _h = build_scene(b, (1280, 720))
        bars = {n.get("id"): n for n in nodes if n.get("t") == "slider"}
        self.assertEqual(hud.SEEK_STEPS, bars["hud-seek"].get("sched"))
        self.assertEqual([5, 300], [hud.SEEK_STEPS["steps"][0][1],
                                    hud.SEEK_STEPS["steps"][-1][1]])
        self.assertNotIn("sched", bars["hud-vol"])
        b.hud.state["duration"] = 0
        nodes, _h = build_scene(b, (1280, 720))
        seek = next(n for n in nodes if n.get("id") == "hud-seek")
        self.assertNotIn("sched", seek)

    def test_wide_viewport_has_all_controls_and_marks(self):
        b, _ctl = self._browser()
        nodes, handlers = build_scene(b, (1280, 720))
        present = ids(nodes)
        for nid in ("hud-pp", "hud-seek-back", "hud-seek-fwd",
                    "hud-ch-prev", "hud-ch-next", "hud-chapters",
                    "hud-audio", "hud-sub", "hud-quality",
                    "hud-mute", "hud-vol", "hud-fs", "hud-clock"):
            self.assertIn(nid, present)
        self.assertTrue(any("Ends at" in (n.get("text") or "")
                            for n in nodes), "ends-at label missing")
        seek = next(n for n in nodes if n.get("id") == "hud-seek")
        self.assertEqual(seek.get("marks"), [0.4, 0.8],
                         "chapter slits should be the interior chapters")

    def test_the_clock_fits_its_own_text_with_no_duration(self):
        """Live TV and unbounded streams report `duration` 0.

        The clock's box is pinned to the widest reading the DURATION can
        produce, which is right while there is one -- position can only
        reach the duration, so that is the ceiling and the bar stops
        shifting once a second. With `dur == 0` that ceiling is "0:00 /
        -0:00" while the text keeps growing with the position, so past an
        hour the position alone is wider than the whole box and the
        non-wrapping Text ellipsizes inside it.

        Asserted on the TEXT, not on box width against text width: the
        renderer ellipsizes to fit, so those two always agree -- the
        measured symptom was `"1:02:03 / 0\u2026"` in a box still sized for
        `"0:00 / -0:00"`. Comparing the widths is a test that cannot fail.
        """
        b, _ctl = self._browser()
        b.hud.state = dict(b.hud.state, duration=0.0, position=3723.0)
        nodes, _handlers = build_scene(b, (1280, 720))
        shown = [n.get("text") for n in nodes
                 if (n.get("text") or "").startswith("1:02:03")]
        self.assertEqual(shown, ["1:02:03 / 0:00"],
                         "the clock ellipsized its own time")

    def test_play_pause_is_where_a_vertical_arrow_lands(self):
        """DOWN off the seek bar has to reach play/pause at every width.

        The renderer otherwise takes whichever control in the row is
        nearest the x the arrow left the bar with -- and which one that is
        moves with the window, because the chapter and seek buttons come
        and go with it. `nav_gravity` names the control instead, and this
        asserts the *scene* carries it: the renderer half is pinned in
        tests/lua/test_renderer.lua, and it is pinned against a
        hand-written node, so nothing there would notice this attribute
        never being emitted.
        """
        b, _ctl = self._browser()
        for size in ((1280, 720), (900, 520), (640, 400)):
            with self.subTest(size=size):
                nodes, _handlers = build_scene(b, size)
                grav = [n.get("id") for n in nodes if n.get("grav")]
                self.assertEqual(grav, ["hud-pp"], size)

    def test_a_photo_has_no_gravity_at_all(self):
        """A photo HUD draws no seek row, so the transport row sits directly
        under the top bar -- and gravity applies to any vertical arrival
        into the row, not just one off the bar. With it on, every DOWN from
        the close button or the SyncPlay button threw the ring a thousand
        pixels left onto play/pause, and UP did not bring it back (play/
        pause's UP goes to the top-LEFT).

        The whole argument for the gravity is disambiguating a full-width
        seek bar. Where there is no seek bar there is nothing to
        disambiguate, so there is nothing to pull.
        """
        b, _ctl = self._browser()
        b.hud.state = dict(b.hud.state, is_photo=True)
        for size in ((1280, 720), (900, 520), (640, 400)):
            with self.subTest(size=size):
                nodes, _handlers = build_scene(b, size)
                self.assertIn("hud-pp", ids(nodes),
                              "a photo lost its play/pause button")
                self.assertEqual(
                    [n.get("id") for n in nodes if n.get("grav")], [], size)

    def _episode(self, b, **kw):
        st = dict(b.hud.state)
        st.update({"title": "Pilot", "series_name": "The Show",
                   "season": 1, "episode": 2})
        st.update(kw)
        b.hud.state = st
        return b

    def test_an_episode_shows_its_series_and_number(self):
        """The old lua OSC got this from mpv's media-title ("Show - s01e02 -
        Pilot"); the HUD read only the item's own name, so an episode called
        "Pilot" gave no clue which show it belonged to."""
        b, _ctl = self._browser()
        self._episode(b)
        nodes, _h = build_scene(b, (1280, 720))
        texts = [n.get("text") or "" for n in nodes]
        self.assertTrue(any("The Show" in t for t in texts),
                        "the series name is not on screen")
        self.assertTrue(any("S1E2" in t for t in texts),
                        "the season/episode number is not on screen")
        self.assertIn("Pilot", texts, "the episode title was lost")

    def test_the_context_is_a_separate_line_not_a_joined_title(self):
        """Joined, a long name runs off the end and is cut mid-word — the
        detail banner learned this, and the top bar is tighter still."""
        b, _ctl = self._browser()
        self._episode(b)
        nodes, _h = build_scene(b, (1280, 720))
        texts = [n.get("text") or "" for n in nodes]
        self.assertNotIn("The Show   ·   S1E2   ·   Pilot", texts)
        self.assertIn("The Show   ·   S1E2", texts)

    def test_a_movie_shows_only_its_title(self):
        b, _ctl = self._browser()
        nodes, _h = build_scene(b, (1280, 720))
        texts = [n.get("text") or "" for n in nodes]
        self.assertIn("Movie", texts)
        self.assertFalse(any("·" in t for t in texts),
                         "a movie grew an empty context line")

    def test_a_series_with_no_numbering_still_names_the_show(self):
        """Either half is worth showing on its own."""
        b, _ctl = self._browser()
        self._episode(b, season=None, episode=None)
        nodes, _h = build_scene(b, (1280, 720))
        self.assertIn("The Show", [n.get("text") or "" for n in nodes])

    def test_a_number_with_no_series_name_still_shows(self):
        b, _ctl = self._browser()
        self._episode(b, series_name="")
        nodes, _h = build_scene(b, (1280, 720))
        self.assertIn("S1E2", [n.get("text") or "" for n in nodes])

    def test_narrow_viewport_drops_optional_controls(self):
        """At 460px the bar keeps what a transport needs and gives up the
        rest.

        The list of survivors GREW when `hud_auto_scale` lowered the
        floor: the seek buttons and the clock now shrink into the space
        instead of being dropped, which is the whole point of the setting
        [iw] -- "first scale the icons down then start sacrificing them".
        Asserted with the setting pinned on, because that is what this
        case is about; the legacy floor has its own case below."""
        from unittest import mock
        from jellyfin_mpv_shim.conf import settings

        b, _ctl = self._browser()
        with mock.patch.multiple(settings, hud_auto_scale=True):
            nodes, _h = build_scene(b, (460, 640))
        present = ids(nodes)
        for nid in ("hud-pp", "hud-prev", "hud-next",
                    "hud-audio", "hud-sub", "hud-mute", "hud-fs",
                    "hud-seek-back", "hud-seek-fwd", "hud-clock"):
            self.assertIn(nid, present)
        for nid in ("hud-ch-prev", "hud-ch-next", "hud-chapters",
                    "hud-quality", "hud-vol"):
            self.assertNotIn(nid, present)
        self.assertFalse(any("Ends at" in (n.get("text") or "")
                             for n in nodes),
                         "ends-at is first to go and must not be here")

    def test_the_legacy_floor_still_drops_them(self):
        """The other side of the setting, so "off is what the previous
        release did" is a claim under test rather than a comment."""
        from unittest import mock
        from jellyfin_mpv_shim.conf import settings

        b, _ctl = self._browser()
        with mock.patch.multiple(settings, hud_auto_scale=False):
            nodes, _h = build_scene(b, (460, 640))
        present = ids(nodes)
        for nid in ("hud-pp", "hud-prev", "hud-next",
                    "hud-audio", "hud-sub", "hud-mute", "hud-fs"):
            self.assertIn(nid, present)
        for nid in ("hud-seek-back", "hud-seek-fwd", "hud-ch-prev",
                    "hud-ch-next", "hud-chapters", "hud-quality",
                    "hud-vol", "hud-clock"):
            self.assertNotIn(nid, present)

    # ------------------------------------------------ the measured fit

    #: Every optional control, by the shed key that owns it. Two of them
    #: own a PAIR, which is the point: half of a symmetric pair is worse
    #: than neither half.
    OPTIONAL = {
        "ends_at": (),                  # a Text, matched by its words
        "volbar": ("hud-vol",),
        "ch_btns": ("hud-ch-prev", "hud-ch-next"),
        "chapters": ("hud-chapters",),
        "favorite": ("hud-fav",),
        "quality": ("hud-quality",),
        "clock": ("hud-clock",),
        "seek_btns": ("hud-seek-back", "hud-seek-fwd"),
    }

    #: Never given up at any width: without these the bar is not a
    #: transport, it is a decoration.
    MANDATORY = ("hud-pp", "hud-prev", "hud-next", "hud-settings",
                 "hud-fs", "hud-audio", "hud-sub", "hud-mute")

    WIDTHS = (1920, 1400, 1280, 1100, 1000, 960, 900, 840, 800, 760,
              720, 680, 640, 600, 560, 520, 480, 440, 400)

    def _bar_extent(self, nodes):
        """(rightmost edge, bar inner right edge) of the transport row."""
        bar = next(n for n in nodes if n.get("id") == "hud-bar")
        right = 0.0
        for n in nodes:
            if n.get("t") in ("icon", "dropdown", "slider", "text") \
                    and n.get("x") is not None \
                    and n.get("y", 0) > bar["y"]:
                right = max(right, n["x"] + (n.get("w") or 0))
        return right, bar["x"] + bar["w"]

    def test_the_bar_fits_at_every_width(self):
        """The invariant the pixel breakpoints were standing in for, and
        did not deliver: measured across 400-1400px before this, the bar
        overflowed its own window at every width between ~700 and ~1000,
        by up to 113px. Nothing showed it because the four track pickers
        absorbed the overflow -- they were the only children of the row
        with no shrink floor -- collapsing to zero width while the
        renderer drew their full-size glyphs across each other (#721)."""
        for width in self.WIDTHS:
            b, _ctl = self._browser()
            nodes, _h = build_scene(b, (width, 720))
            right, limit = self._bar_extent(nodes)
            with self.subTest(width=width):
                self.assertLessEqual(
                    right, limit + 0.5,
                    "the transport row runs %.0fpx past the bar"
                    % (right - limit))

    def test_nothing_is_given_up_that_did_not_need_to_be(self):
        """Shedding is a last resort, so a bar with room keeps
        everything. The half this guards is a `_shed` that drops the
        whole order the moment one control does not fit."""
        b, _ctl = self._browser()
        nodes, _h = build_scene(b, (1920, 720))
        present = ids(nodes)
        for key, node_ids in self.OPTIONAL.items():
            for nid in node_ids:
                with self.subTest(key=key, id=nid):
                    self.assertIn(nid, present)
        self.assertEqual(b.hud.shed, set())

    def test_the_mandatory_controls_survive_any_width(self):
        for width in self.WIDTHS:
            b, _ctl = self._browser()
            nodes, _h = build_scene(b, (width, 720))
            present = ids(nodes)
            for nid in self.MANDATORY:
                with self.subTest(width=width, id=nid):
                    self.assertIn(nid, present)

    def test_a_pair_is_never_half_present(self):
        """`seek_btns` and `ch_btns` each tag TWO buttons. A bar with
        Back-10 and no Forward-30 is worse than a bar with neither, and
        the shared key is what makes that structural rather than
        remembered [iw]."""
        for width in self.WIDTHS:
            b, _ctl = self._browser()
            nodes, _h = build_scene(b, (width, 720))
            present = ids(nodes)
            for key in ("seek_btns", "ch_btns"):
                got = [nid for nid in self.OPTIONAL[key]
                       if nid in present]
                with self.subTest(width=width, key=key):
                    self.assertIn(len(got), (0, 2),
                                  "%s is half there: %s" % (key, got))

    def test_controls_go_in_the_documented_order(self):
        """As the window narrows a control may leave and must not come
        back, and what leaves is a prefix of `SHED_ORDER` -- the priority
        the old breakpoints encoded [iw]. Asserted over the whole sweep
        rather than at one width: the failure this is named for is an
        order that is right at 900 and inverted at 600."""
        from jellyfin_mpv_shim.mpvtk_browser.hud import SHED_ORDER

        previous = set()
        for width in self.WIDTHS:      # widest first
            b, _ctl = self._browser()
            build_scene(b, (width, 720))
            shed = b.hud.shed
            with self.subTest(width=width):
                self.assertTrue(
                    previous <= shed,
                    "%s came back at %dpx"
                    % (sorted(previous - shed), width))
                order = [k for k in SHED_ORDER if k in shed]
                self.assertEqual(
                    order, list(SHED_ORDER)[:len(order)],
                    "shed %s, which is not a prefix of the order"
                    % sorted(shed))
            previous = shed

    #: Widths, out of the 511 swept below, at which a control returns as
    #: the window narrows. **Not zero, and the number is a ratchet rather
    #: than a target** -- see `test_a_control_almost_never_comes_back`.
    MAX_NON_MONOTONE = 3

    def test_a_control_almost_never_comes_back(self):
        """Dragging the edge inward should only ever take controls away.

        It very nearly does. Every control sizes from one `sz(HUD_ICON)`,
        so they round down together and the row's natural width falls in
        ~16px cliffs while the room for it falls smoothly -- slack
        sawtooths, and a control sitting near zero can return for a couple
        of pixels either side of a cliff. `build_hud` snaps the decision
        to the bottom of the glyph step, which halves it (6 widths -> 3,
        measured on this sweep), but cannot remove it: the clock and the
        "Ends at" label step on FONT metrics, whose period is different
        again.

        Removing the rest means measuring the row twice per repaint -- the
        controls at the largest size in a width bucket against the room at
        the smallest -- which is a build of every widget more than the bar
        currently does, to close a 2px window in a drag gesture. Recorded
        as a bound instead, so it cannot quietly get worse. The same class
        of bug, and the same conclusion, as `music.py`'s NP_TITLE_W.
        """
        seen = []
        previous = set()
        for width in range(1400, 379, -2):
            b, _ctl = self._browser()
            build_scene(b, (width, 720))
            if not previous <= b.hud.shed:
                seen.append((width, sorted(previous - b.hud.shed)))
            previous = b.hud.shed
        self.assertLessEqual(
            len(seen), self.MAX_NON_MONOTONE,
            "controls come back at %d widths, was at most %d: %s"
            % (len(seen), self.MAX_NON_MONOTONE, seen))

    def test_the_set_does_not_flicker_as_the_clock_ticks(self):
        """The clock is the one control whose width changes DURING an
        item -- "50:00 / 1:30:00" gains two characters at the hour mark --
        and it is measured like everything else. If that ever decides a
        shed, a control vanishes mid-film at no boundary the user can
        see."""
        for width in self.WIDTHS:
            sheds = []
            for pos in (0.0, 59.0, 3599.0, 3601.0, 7000.0):
                b, _ctl = self._browser()
                b.hud.state = dict(b.hud.state, position=pos,
                                   duration=7200.0)
                build_scene(b, (width, 720))
                sheds.append(b.hud.shed)
            with self.subTest(width=width):
                self.assertEqual(
                    [sorted(x) for x in sheds],
                    [sorted(sheds[0])] * len(sheds),
                    "the shed set moved as the position advanced")

    def test_the_gear_offers_quality_exactly_when_the_bar_lost_it(self):
        """The row used to appear below a pixel breakpoint. Width was
        always the weaker question -- at 600px it said the button was on
        screen while the bar it sat in overflowed by 36 -- and there is no
        breakpoint left to ask."""
        for width in self.WIDTHS:
            b, _ctl = self._browser()
            b.hud.menu = "root"
            nodes, _h = build_scene(b, (width, 720))
            # The gear menu is one renderer-drawn node carrying its rows
            # in `items`; there are no Text nodes to search.
            menu = next((n for n in nodes if n.get("t") == "menu"), None)
            self.assertIsNotNone(menu, "the gear menu did not render")
            offered = any("Change Video Quality" in row
                          for row in menu.get("items") or [])
            on_bar = "hud-quality" in ids(nodes)
            with self.subTest(width=width):
                self.assertNotEqual(
                    offered, on_bar,
                    "Video Quality is %s at %dpx"
                    % ("in both places" if offered else "in neither",
                       width))

    # ------------------------------------------- the accessibility floor

    def _floor(self, **opts):
        from unittest import mock
        from jellyfin_mpv_shim.conf import settings
        from jellyfin_mpv_shim.mpvtk_browser import hud

        with mock.patch.multiple(settings, **opts):
            return hud.hud_scale_floor()

    def test_off_is_exactly_the_old_behaviour(self):
        """Off is the compatibility setting [iw], not a third behaviour
        nobody has seen -- so it is the literal number the bar shipped
        with, and this test is what stops it drifting into "1.0, no
        scaling at all"."""
        self.assertEqual(self._floor(hud_auto_scale=False), 0.72)

    def test_on_lets_the_smallest_target_reach_the_wcag_minimum(self):
        """The floor is the fraction at which the trigger box -- the
        smallest interactive thing on the bar -- is exactly 24 logical
        px. Asserted through `trigger_box` rather than against 0.51, so
        changing HUD_ICON moves the floor instead of breaking this."""
        from jellyfin_mpv_shim.mpvtk.widgets import trigger_box
        from jellyfin_mpv_shim.mpvtk_browser.hud import HUD_ICON, MIN_TARGET_PX

        floor = self._floor(hud_auto_scale=True)
        self.assertAlmostEqual(trigger_box(HUD_ICON) * floor,
                               MIN_TARGET_PX, places=6)
        self.assertLess(floor, 0.72,
                        "the point of the setting is to shrink FURTHER")

    def test_the_floor_does_not_move_with_ui_scale(self):
        """**The correction this setting's plan needed.** `ui_scale` is
        either mpv's `display-hidpi-scale` or a number the user forced,
        and dividing the floor by it is wrong both ways: on the first,
        logical px are already density-independent, so dividing would
        allow ~12 CSS px targets on exactly the HiDPI machines #721 came
        from; on the second, someone who sets it to 2 to read the screen
        across a room is asking for BIGGER, and shrinking back to a 24px
        target undoes what they asked for.

        So raising `ui_scale` may only ever make a target physically
        larger. Asserted as a constant floor, which is what delivers
        that."""
        from jellyfin_mpv_shim.mpvtk import scaling

        was = scaling.scale()
        try:
            floors = []
            for factor in (1.0, 1.5, 2.0, 3.5):
                scaling.set_scale(factor)
                floors.append(round(self._floor(hud_auto_scale=True), 9))
            self.assertEqual(floors, [floors[0]] * 4,
                             "the floor moved with ui_scale")
        finally:
            scaling.set_scale(was)

    def test_the_lower_floor_sheds_strictly_less(self):
        """Shrink first, sacrifice second [iw]. Smaller controls fit in
        less room, so at every width the accessibility floor must give up
        no MORE than the legacy one -- if it ever gave up more, shrinking
        would be costing controls rather than saving them."""
        from unittest import mock
        from jellyfin_mpv_shim.conf import settings

        for width in self.WIDTHS:
            sheds = {}
            for on in (True, False):
                b, _ctl = self._browser()
                with mock.patch.multiple(settings, hud_auto_scale=on):
                    build_scene(b, (width, 720))
                sheds[on] = b.hud.shed
            with self.subTest(width=width):
                self.assertLessEqual(
                    sheds[True], sheds[False],
                    "auto-scale gave up %s that the legacy floor kept"
                    % sorted(sheds[True] - sheds[False]))

    def test_it_keeps_more_controls_somewhere_in_the_range(self):
        """The premise of the test above: a subset relation is satisfied
        by giving up exactly the same thing at every width, which would
        make the setting do nothing at all."""
        from unittest import mock
        from jellyfin_mpv_shim.conf import settings

        better = 0
        for width in self.WIDTHS:
            counts = {}
            for on in (True, False):
                b, _ctl = self._browser()
                with mock.patch.multiple(settings, hud_auto_scale=on):
                    build_scene(b, (width, 720))
                counts[on] = len(b.hud.shed)
            if counts[True] < counts[False]:
                better += 1
        self.assertGreater(better, 0,
                           "auto-scale never kept a control the legacy "
                           "floor dropped, so the setting is inert")

    def test_the_bar_still_fits_with_the_floor_lowered(self):
        """The fit is measured, so it should hold at any floor -- but
        this is the pair of `test_the_bar_fits_at_every_width`, which
        runs at the default. A floor change that broke the fit would
        otherwise only show up once the setting shipped."""
        from unittest import mock
        from jellyfin_mpv_shim.conf import settings

        for width in self.WIDTHS:
            b, _ctl = self._browser()
            with mock.patch.multiple(settings, hud_auto_scale=True):
                nodes, _h = build_scene(b, (width, 720))
            right, limit = self._bar_extent(nodes)
            with self.subTest(width=width):
                self.assertLessEqual(right, limit + 0.5)

    def test_volume_mute_fullscreen_and_clock_toggle(self):
        b, ctl = self._browser()
        nodes, handlers = build_scene(b, (1280, 720))
        handlers["hud-mute"]["click"]()
        handlers["hud-vol"]["change"](30)
        handlers["hud-fs"]["click"]()
        names = [c[0] for c in ctl.transport]
        for n in ("toggle_mute", "set_volume", "toggle_fullscreen"):
            self.assertIn(n, names)
        # clock click flips total -> negative remaining
        clock = next(n for n in nodes
                     if (n.get("text") or "").startswith("0:50 / "))
        self.assertIn("1:40", clock["text"])
        handlers["hud-clock"]["click"]()
        self.assertTrue(b.hud.tc_remaining)
        nodes, _h = build_scene(b, (1280, 720))
        self.assertTrue(any((n.get("text") or "") == "0:50 / -0:50"
                            for n in nodes),
                        "remaining-time clock missing")

    def test_seek_bar_range_shading(self):
        b, _ctl = self._browser()
        b.hud.state["ranges"] = [[10.0, 40.0], [90.0, 100.0]]
        nodes, _h = build_scene(b, (1280, 720))
        seek = next(n for n in nodes if n.get("id") == "hud-seek")
        self.assertEqual(seek.get("ranges"), [[0.1, 0.4], [0.9, 1.0]])
        self.assertTrue(seek.get("pv"),
                        "seek bar must opt into the renderer's preview")

    def test_no_python_side_preview_bubble(self):
        """The scrub bubble is the renderer's, not a scene node.

        It used to be built here from a hover event, which meant a whole
        HUD rebuild per pointer move (#618) and a box whose width Python
        guessed rather than measured (#612). All that is left on this side
        is the flag that tells the renderer the bar has one.
        """
        b, _ctl = self._browser()
        nodes, handlers = build_scene(b, (1280, 720))
        self.assertNotIn("hud-preview", ids(nodes))
        self.assertNotIn("hover", handlers["hud-seek"],
                         "the seek bar must not ask for hover events")
        self.assertNotIn("hover_end", handlers["hud-seek"])
        self.assertFalse(hasattr(b.hud, "hover"),
                         "hover state has no owner on this side any more")

    def test_hud_does_not_move_the_subtitles(self):
        """The bar draws over them, like jellyfin-web. Raising them only
        ever worked for SRT (mpv's own sub-margin does not reach an
        image/ASS track), so the same film moved its subtitles or not
        depending on which track you picked (#620)."""
        b, ctl = self._browser()
        b.hud.on_hud(True)
        b.hud.on_hud(False)
        self.assertEqual(
            [c for c in ctl.transport if "sub" in c[0]], [],
            "the HUD is still touching subtitle placement")

    def test_mid_viewport_keeps_quality_drops_chapters(self):
        b, _ctl = self._browser()
        nodes, _h = build_scene(b, (620, 640))
        present = ids(nodes)
        self.assertIn("hud-quality", present)
        self.assertIn("hud-seek-back", present)
        self.assertNotIn("hud-chapters", present)
        self.assertNotIn("hud-ch-prev", present)

    def test_seek_step_buttons_seek_relative(self):
        b, ctl = self._browser()
        _nodes, handlers = build_scene(b, (1280, 720))
        handlers["hud-seek-back"]["click"]()
        handlers["hud-seek-fwd"]["click"]()
        self.assertIn(("seek_relative", (-10,)), ctl.transport)
        self.assertIn(("seek_relative", (30,)), ctl.transport)

    def test_chapter_jump_buttons(self):
        """The buttons ask the player for a chapter rather than working the
        target out and seeking there: one definition of "previous chapter"
        (player.chapter_target, shared with the mouse buttons), and the jump
        goes through SyncPlay like every other seek."""
        b, ctl = self._browser()
        _nodes, handlers = build_scene(b, (1280, 720))
        handlers["hud-ch-prev"]["click"]()
        handlers["hud-ch-next"]["click"]()
        self.assertIn(("chapter_seek", (-1,)), ctl.transport)
        self.assertIn(("chapter_seek", (1,)), ctl.transport)

class TestHudScrimAndAutohide(unittest.TestCase):
    """#620: the shading over the picture was the first thing anyone
    mentioned, and the controls never hid on a paused film."""

    def setUp(self):
        from jellyfin_mpv_shim.conf import settings
        self.settings = settings
        for key in ("hud_scrim", "hud_autohide", "hud_hide_secs",
                    "hud_wake_deadzone"):
            self.addCleanup(setattr, settings, key, getattr(settings, key))

    def _browser(self):
        ctl = HudController()
        b = MpvtkBrowser(app=None, source=FakeSource(), controller=ctl)
        b._browsing = False
        b.hud.shown = True
        b.hud.state = {"stopped": False, "is_audio": False,
                       "title": "Movie", "position": 50.0,
                       "duration": 100.0, "paused": False,
                       "volume": 80, "muted": False}
        return b, ctl

    def _scene(self, style):
        self.settings.hud_scrim = style
        b, _ctl = self._browser()
        return build_scene(b, (1280, 720))[0]

    def _scrims(self, style):
        return [n for n in self._scene(style) if n.get("t") == "grad"]

    #: The two ramps are told apart by WHERE they are, not by how tall they
    #: are: the bottom one is anchored "sw" and the top one "nw". Sorting by
    #: height was fine only while the bottom was always the taller, which
    #: stopped being true when the default came down to 200.
    def _bottom(self, style):
        return max(self._scrims(style), key=lambda g: g["y"])

    def _top(self, style):
        return min(self._scrims(style), key=lambda g: g["y"])

    def test_the_default_ramp_reaches_over_the_scrubber(self):
        """The functional requirement, rather than a number: the ramp has to
        start above the bar's own controls or they sit on bare picture. This
        is what a lowered SCRIM_MAX has to keep being true."""
        nodes = self._scene("default")
        bottom = max((n for n in nodes if n.get("t") == "grad"),
                     key=lambda g: g["y"])
        seek = next(n for n in nodes if n.get("id") == "hud-seek")
        bar = next(n for n in nodes if n.get("id") == "hud-bar")
        self.assertLess(bottom["y"], seek["y"],
                        "the scrubber sits above the shading")
        self.assertLess(bottom["y"], bar["y"],
                        "the bar's top edge sits above the shading")

    def test_a_stream_with_no_duration_gets_no_scrub_preview(self):
        """A live channel reports no duration. `max` is floored at 1.0 so
        the renderer's frac has a divisor, which also defeats its own
        `max > 0` guard -- so the bubble tracked the pointer along the bar
        reading 0:00 the whole way. Guarded like `marks` and `ranges`."""
        self.settings.hud_scrim = "default"
        b, _ctl = self._browser()
        b.hud.state = dict(b.hud.state, duration=0)
        nodes, _h = build_scene(b, (1280, 720))
        seek = next(n for n in nodes if n.get("id") == "hud-seek")
        self.assertFalse(seek.get("pv"),
                         "a durationless stream offers a scrub preview")
        b.hud.state = dict(b.hud.state, duration=100.0)
        nodes, _h = build_scene(b, (1280, 720))
        seek = next(n for n in nodes if n.get("id") == "hud-seek")
        self.assertTrue(seek.get("pv"), "a real timeline lost its preview")

    def test_a_retired_scrim_value_reads_as_the_default(self):
        """"half" was offered while this branch was in flight and is gone.
        A config that still says it must draw the default ramp, not nothing
        -- which is what an unrecognised value has to do for every enum
        here, and is why no migration was written for it."""
        self.assertEqual(
            [(g["y"], g["h"]) for g in self._scrims("half")],
            [(g["y"], g["h"]) for g in self._scrims("default")])

    def test_the_offered_values_are_the_ones_that_draw(self):
        """The picker and the renderer agreeing is the whole contract; a
        value in the list that draws nothing is a dead option."""
        from jellyfin_mpv_shim.mpvtk_browser import config as cfg
        offered = {v for _l, v in cfg.LABELED_ENUMS["hud_scrim"]}
        self.assertEqual(offered, {"default", "panel", "none"})
        for value in offered:
            with self.subTest(scrim=value):
                nodes = self._scene(value)
                bar = next(n for n in nodes if n.get("id") == "hud-bar")
                grads = [n for n in nodes if n.get("t") == "grad"]
                self.assertTrue(
                    grads or bar.get("a", 0) > 0 or value == "none",
                    "%r shades nothing at all" % value)

    def _bar(self, style):
        self.settings.hud_scrim = style
        b, _ctl = self._browser()
        nodes, _h = build_scene(b, (1280, 720))
        return next(n for n in nodes if n.get("id") == "hud-bar")

    def test_panel_draws_no_gradient_and_backs_the_bars_instead(self):
        self.assertEqual(self._scrims("panel"), [])
        self.assertTrue(self._bar("panel").get("a", 255) > 0,
                        "the bar has no band behind it")

    def test_the_bars_exist_as_nodes_even_with_nothing_drawn(self):
        """The renderer holds the auto-hide off while the pointer is over
        them, which means it has to find them in the scene -- and layout
        only emits a container that has something to draw."""
        self.assertEqual(self._bar("none").get("a"), 0)

    def test_none_draws_nothing_and_asks_for_the_text_halo(self):
        """Legibility has to come from somewhere: with no shading the
        renderer gives the glyphs a dark halo instead."""
        from jellyfin_mpv_shim.mpvtk_browser.gateway.hud import HudMixin

        self.assertEqual(self._scrims("none"), [])
        self.settings.hud_scrim = "none"
        self.assertTrue(HudMixin().hud_key_opts()["shadow"])
        self.settings.hud_scrim = "default"
        self.assertFalse(HudMixin().hud_key_opts()["shadow"])

    def test_the_bars_carry_the_ids_the_renderer_hover_test_needs(self):
        b, _ctl = self._browser()
        nodes, _h = build_scene(b, (1280, 720))
        present = ids(nodes)
        for nid in ("hud-bar", "hud-topbar"):
            self.assertIn(nid, present)

    def test_the_autohide_policy_travels_with_the_engage(self):
        """Which is what makes a settings change stick without a restart:
        engage re-sends it every time."""
        from jellyfin_mpv_shim.mpvtk_browser.gateway.hud import HudMixin

        self.settings.hud_autohide = "always"
        self.settings.hud_hide_secs = 1.5
        self.settings.hud_wake_deadzone = 12
        opts = HudMixin().hud_key_opts()
        self.assertEqual(opts["mode"], "always")
        self.assertEqual(opts["hide"], 1.5)
        self.assertEqual(opts["deadzone"], 12)


class TestPlaybackHudMenusAndFavorite(unittest.TestCase):
    def _browser(self, size=(1280, 720)):
        ctl = HudController()
        b = MpvtkBrowser(app=None, source=FakeSource(), controller=ctl)
        b._browsing = False
        b.hud.shown = True
        b.hud.state = {"stopped": False, "is_audio": False,
                        "title": "Movie", "position": 50.0,
                        "duration": 100.0, "paused": False,
                        "favorite": False}
        return b, ctl

    def test_favorite_button_toggles(self):
        b, ctl = self._browser()
        nodes, handlers = build_scene(b, (1280, 720))
        self.assertIn("hud-fav", ids(nodes))
        handlers["hud-fav"]["click"]()
        self.assertIn(("hud_action", ("toggle-favorite", None)),
                      ctl.transport)
        self.assertTrue(b.hud.state["favorite"], "optimistic flip")
        nodes, _h = build_scene(b, (460, 640))
        self.assertNotIn("hud-fav", ids(nodes),
                         "favorite hides below 560px")

    def test_settings_menu_root_and_speed_flow(self):
        b, ctl = self._browser()
        nodes, handlers = build_scene(b, (1280, 720))
        self.assertIn("hud-settings", ids(nodes))
        self.assertNotIn("hud-menu", ids(nodes))
        handlers["hud-settings"]["click"]()
        self.assertEqual(b.hud.menu, "root")
        nodes, handlers = build_scene(b, (1280, 720))
        menu = next(n for n in nodes if n.get("id") == "hud-menu")
        labels = menu["items"]
        # parity with the lua gear sheet, minus what this HUD puts on the
        # bar itself — see TestTheGearDoesNotRepeatTheBar below.
        for want in ("Speed", "Aspect", "Profile",
                     "Subtitle Size", "Subtitle Position",
                     "Subtitle Color", "Playback Info",
                     "Screenshot", "Unplayed"):
            self.assertTrue(any(want.lower() in l.lower()
                                for l in labels),
                            "missing %r in %r" % (want, labels))
        # "Playback Info" is OURS (#10), and it replaced the row that
        # toggled mpv's stats.lua overlay rather than sitting beside it.
        # mpv's is still one keypress away on `i`/`I` and answers a
        # different question -- what the decoder is doing, rather than what
        # the server is sending -- so the two are not rivals for one row.
        # The lua OSC's own gear sheet still carries it; see
        # osc_bridge._labels, which this does not touch.
        self.assertFalse(any("playback data" in l.lower() for l in labels),
                         "the gear kept mpv's overlay row as well: %r"
                         % (labels,))
        idx = next(i for i, l in enumerate(labels)
                   if "Playback Speed" in l)
        handlers["hud-menu"]["select"](idx, labels[idx])
        self.assertEqual(b.hud.menu, "speed")
        nodes, handlers = build_scene(b, (1280, 720))
        menu = next(n for n in nodes if n.get("id") == "hud-menu")
        # controller has no real speed -> default 1.0 gets the check
        # (layout resolves icon names to path data; presence is enough)
        self.assertTrue(menu["icons"][menu["items"].index("1x")])
        self.assertFalse(menu["icons"][menu["items"].index("0.5x")])
        two = menu["items"].index("2x")
        handlers["hud-menu"]["select"](two, "2x")
        self.assertIn(("set_speed", (2.0,)), ctl.transport)
        self.assertIsNone(b.hud.menu, "leaf selection closes the menu")

    def test_the_gear_offers_deinterlace(self):
        """A per-session force, for the file that IS interlaced and does
        not say so. The durable answer is `deinterlace_auto` in Settings;
        this is the one you reach for mid-episode."""
        b, ctl = self._browser()
        b.hud.menu = "root"
        nodes, handlers = build_scene(b, (1280, 720))
        menu = next(n for n in nodes if n.get("id") == "hud-menu")
        idx = next(i for i, l in enumerate(menu["items"])
                   if "deinterlace" in l.lower())
        self.assertFalse(menu["icons"][idx], "ticked before anyone asked")
        handlers["hud-menu"]["select"](idx, menu["items"][idx])
        self.assertIn(("toggle_deinterlace", ()), ctl.transport)

    def test_the_deinterlace_row_reports_what_mpv_is_doing(self):
        """Three states, and the middle one is why the row is not a plain
        checkbox: with `deinterlace_auto` on, "not forced" is not "off"."""
        for answer, ticked, label_has in (((False, False), False, None),
                                          ((True, False), True, None),
                                          ((False, True), False, "auto")):
            with self.subTest(answer=answer):
                b, ctl = self._browser()
                ctl.deinterlace_answer = answer
                b.hud.menu = "root"
                nodes, _h = build_scene(b, (1280, 720))
                menu = next(n for n in nodes if n.get("id") == "hud-menu")
                idx = next(i for i, l in enumerate(menu["items"])
                           if "deinterlace" in l.lower())
                self.assertEqual(bool(menu["icons"][idx]), ticked)
                if label_has:
                    self.assertIn(label_has, menu["items"][idx].lower())

    def test_the_deinterlace_row_does_not_toggle_from_a_stale_read(self):
        """A gear menu can sit open across a queue advance. The tick is a
        snapshot -- it is drawn -- but the ACTION must re-read, or a row
        built when deinterlacing was off toggles it off again."""
        b, ctl = self._browser()
        b.hud.menu = "root"
        nodes, handlers = build_scene(b, (1280, 720))
        menu = next(n for n in nodes if n.get("id") == "hud-menu")
        idx = next(i for i, l in enumerate(menu["items"])
                   if "deinterlace" in l.lower())
        # ...something else turns it on while the menu is up.
        ctl.deinterlace_answer = (True, False)
        handlers["hud-menu"]["select"](idx, menu["items"][idx])
        self.assertEqual(ctl.deinterlace_answer, (False, False),
                         "the row toggled from the state it was drawn with")

    def test_the_gear_does_not_repeat_the_bar(self):
        """SyncPlay and Video Quality have their own buttons on the bar, so
        a row for each in the gear's root is a second door to the same
        sheet a few pixels away."""
        b, _ctl = self._browser()
        b.hud.menu = "root"
        nodes, _handlers = build_scene(b, (1280, 720))
        self.assertIn("hud-syncplay", ids(nodes), "no SyncPlay button")
        self.assertIn("hud-quality", ids(nodes), "no Quality button")
        labels = next(n for n in nodes
                      if n.get("id") == "hud-menu")["items"]
        for gone in ("SyncPlay", "Quality"):
            self.assertFalse(any(gone.lower() in l.lower() for l in labels),
                             "%r is in both the bar and the gear: %r"
                             % (gone, labels))

    def test_quality_returns_to_the_gear_when_its_button_is_gone(self):
        """Below 560px the bar drops the Quality button, and there the gear
        row is the only way to reach it. Dropping it unconditionally would
        make the setting unreachable on a narrow window rather than
        un-duplicated."""
        b, _ctl = self._browser()
        b.hud.menu = "root"
        nodes, _handlers = build_scene(b, (460, 640))
        self.assertNotIn("hud-quality", ids(nodes))
        labels = next(n for n in nodes
                      if n.get("id") == "hud-menu")["items"]
        self.assertTrue(any("quality" in l.lower() for l in labels),
                        "Video Quality is unreachable at this width: %r"
                        % (labels,))

    def test_the_aspect_menu_offers_both_fills_as_one_choice(self):
        """#853. The fill rows and the ratio rows are one choice, so only
        one carries the tick: with a zoom in effect, Auto is not ticked
        even though no aspect is forced."""
        b, ctl = self._browser()
        ctl.get_fill = lambda: "zoom"
        b.hud.menu = "aspect"
        nodes, handlers = build_scene(b, (1280, 720))
        menu = next(n for n in nodes if n.get("id") == "hud-menu")
        items = menu["items"]
        zoom = items.index("Zoom to fill (crop)")
        stretch = items.index("Stretch to fill")
        self.assertTrue(menu["icons"][zoom])
        self.assertFalse(menu["icons"][items.index("Auto")])
        self.assertFalse(menu["icons"][stretch])
        handlers["hud-menu"]["select"](stretch, items[stretch])
        self.assertIn(("set_fill", ("stretch",)), ctl.transport)

    def test_every_way_mpv_says_no_forced_ratio_ticks_auto(self):
        """-1 is mpv's default and -2 its "no container ratio either"; a
        `video-aspect-override` in the user's mpv.conf can hold both."""
        for held, auto in ((-1.0, True), (-2.0, True), (4 / 3, False)):
            with self.subTest(held):
                b, ctl = self._browser()
                ctl.get_aspect = lambda held=held: held
                b.hud.menu = "aspect"
                nodes, _h = build_scene(b, (1280, 720))
                menu = next(n for n in nodes if n.get("id") == "hud-menu")
                self.assertEqual(
                    auto, bool(menu["icons"][menu["items"].index("Auto")]))

    def test_settings_menu_back_and_dismiss(self):
        b, _ctl = self._browser()
        b.hud.menu = "aspect"
        nodes, handlers = build_scene(b, (1280, 720))
        menu = next(n for n in nodes if n.get("id") == "hud-menu")
        self.assertEqual(menu["items"][0], "Back")
        handlers["hud-menu"]["select"](0, "Back")
        self.assertEqual(b.hud.menu, "root")
        _nodes, handlers = build_scene(b, (1280, 720))
        handlers["hud-menu"]["dismiss"]()
        self.assertIsNone(b.hud.menu)

    def test_top_bar_back_title_syncplay(self):
        b, ctl = self._browser()
        nodes, handlers = build_scene(b, (1280, 720))
        present = ids(nodes)
        self.assertIn("hud-back", present)
        self.assertIn("hud-syncplay", present)
        # the title renders in the top header row, in the top strip
        title = next(n for n in nodes
                     if n.get("text") == "Movie" and n.get("y", 999) < 80)
        self.assertLess(title["y"], 80)
        # back yields to the library (stop_to_browser via controller)
        handlers["hud-back"]["click"]()
        self.assertIn(("stop", ()), ctl.transport)
        # the top SyncPlay button opens its sheet standalone: no Back
        # row, anchored at the button
        handlers["hud-syncplay"]["click"]()
        self.assertEqual(b.hud.menu, "syncplay")
        self.assertEqual(b.hud.menu_anchor, "hud-syncplay")
        nodes, _h = build_scene(b, (1280, 720))
        menu = next(n for n in nodes if n.get("id") == "hud-menu")
        self.assertNotIn("Back", menu["items"])
        self.assertIn("None (Disabled)", menu["items"])
        # ... while the same sheet from the gear keeps its Back row
        b.hud.menu = None
        b.hud.menu_anchor = "hud-settings"
        b.hud.menu = "syncplay"
        nodes, _h = build_scene(b, (1280, 720))
        menu = next(n for n in nodes if n.get("id") == "hud-menu")
        self.assertEqual(menu["items"][0], "Back")

    def test_no_syncplay_button_without_syncplay_state(self):
        b, ctl = self._browser()
        ctl.menu_state.pop("syncplay")
        nodes, _h = build_scene(b, (1280, 720))
        self.assertIn("hud-back", ids(nodes))
        self.assertNotIn("hud-syncplay", ids(nodes))

    def test_sub_style_submenu_routes_verb(self):
        b, ctl = self._browser()
        b.hud.menu = "sub_size"
        ctl.menu_state["sub_style"] = {"size": {
            "current": "Normal",
            "options": [{"id": 0, "label": "Small", "selected": False},
                        {"id": 1, "label": "Normal", "selected": True}],
        }}
        nodes, handlers = build_scene(b, (1280, 720))
        menu = next(n for n in nodes if n.get("id") == "hud-menu")
        idx = menu["items"].index("Small")
        handlers["hud-menu"]["select"](idx, "Small")
        self.assertIn(("hud_action", ("set-sub-size", 0)), ctl.transport)
        # a group the state blob doesn't carry renders only the Back row
        b.hud.menu = "sub_color"
        ctl.menu_state.pop("sub_style")
        nodes, _h = build_scene(b, (1280, 720))
        menu = next(n for n in nodes if n.get("id") == "hud-menu")
        self.assertEqual(menu["items"], ["Back"])

class TestHudLifecycleWiring(unittest.TestCase):
    def test_set_app_rewires_callbacks(self):
        b = MpvtkBrowser(app=None, source=FakeSource(),
                         controller=HudController())
        app = StubHudApp()
        b.hud.shown = True
        b.set_app(app)
        self.assertEqual(app.on_nav, b._on_nav_mode)
        self.assertEqual(app.on_hud, b.hud.on_hud)
        self.assertEqual(app.on_hud_skip, b.hud.on_skip)
        self.assertEqual(app.on_clipboard_error, b._on_clipboard_error)
        self.assertEqual(app.on_forward, b._on_mouse_forward)
        self.assertFalse(b.hud.shown,
                         "a fresh renderer has no summoned HUD")

class TestPlaybackDoesNotBlockTheLoop(unittest.TestCase):
    """Starting playback is seconds of work — build a Media, ask the server
    for PlaybackInfo, load the file into mpv under the player's lock. It ran
    on the loop thread, so the UI dispatched no events and drew no frames
    until playback began: click a movie, the browser freezes.

    The episode path was worse. It ran inside a `run_async` `on_done`, which
    `run_async` invokes while HOLDING `_lock` — so every other worker's
    callback and any `navigate()` (which needs `_lock` to bump the epoch)
    queued up behind it too.

    These use the REAL pool: with _SyncPool the work happens inline and
    every one of them would pass against the blocking version.
    """

    # The fake start blocks this long; the caller must return far sooner.
    BLOCK_FOR = 30.0
    MUST_RETURN_WITHIN = 2.0

    def _browser(self):
        self.started = threading.Event()
        self.release = threading.Event()
        ctl = FakeController()

        def blocking_play(*a, **k):
            self.started.set()
            # Long, and released only in cleanup: a short wait would simply
            # time out and let the BLOCKING version return, so the test
            # would pass against the bug it exists to catch.
            self.release.wait(self.BLOCK_FOR)

        ctl.play = blocking_play
        ctl.play_list = blocking_play
        b = MpvtkBrowser(app=None, source=FakeSource(), controller=ctl)
        self.addCleanup(self.release.set)
        return b

    def _assert_returns_promptly(self, call):
        t0 = time.time()
        call()
        elapsed = time.time() - t0
        self.assertTrue(self.started.wait(5), "playback never started")
        self.assertLess(
            elapsed, self.MUST_RETURN_WITHIN,
            "the caller was blocked for %.1fs while playback started"
            % elapsed)

    def test_starting_a_movie_returns_immediately(self):
        b = self._browser()
        self._assert_returns_promptly(
            lambda: b._play({"Id": "m1", "Type": "Movie"}, "srv1"))

    def test_starting_a_list_returns_immediately(self):
        b = self._browser()
        self._assert_returns_promptly(
            lambda: b._play_list(["a1", "a2"], "srv1", 0, audio=True))

    def test_an_episode_start_does_not_hold_the_lock(self):
        """The one that also starved every other worker: navigate() needs
        _lock to bump the epoch, and on_done holds it for the whole start."""
        b = self._browser()
        b._play({"Id": "e1", "Type": "Episode", "SeriesId": "sh1"}, "srv1")
        self.assertTrue(self.started.wait(5), "playback never started")

        # _lock must be free while the start is in flight.
        done = threading.Event()

        def navigator():
            b._bump_epoch()
            done.set()

        threading.Thread(target=navigator, daemon=True).start()
        self.assertTrue(done.wait(5),
                        "_lock was held across the playback start")

    def test_a_failed_start_says_so(self):
        ctl = FakeController()

        def boom(*a, **k):
            raise RuntimeError("no route to server")

        ctl.play = boom
        b = MpvtkBrowser(app=None, source=FakeSource(), controller=ctl)
        b._pool = _SyncPool()
        b._play({"Id": "m1", "Type": "Movie"}, "srv1")
        self.assertIn("playback", b.status.lower())

class TestPlaybackLifecycle(unittest.TestCase):
    def setUp(self):
        self.ctl = FakeController()
        self.b = MpvtkBrowser(app=None, source=FakeSource(),
                              controller=self.ctl)
        # Starting playback is off the loop thread now (see _play_async), so
        # the assertions below need it to have actually happened.
        # TestPlaybackDoesNotBlockTheLoop covers the asynchrony itself.
        self.b._pool = _SyncPool()

    def test_click_playable_opens_detail(self):
        self.b._open_item({"Id": "m1", "Name": "Alpha", "Type": "Movie"})
        self.assertEqual(self.b.route["kind"], "detail")
        self.assertEqual(self.b.route["item_id"], "m1")
        self.assertTrue(self.b._browsing, "opening detail must not yield")

    def test_play_holds_the_window_then_yields_once_playback_reports(self):
        """The yield is deferred to the first playstate.

        It used to happen at play intent, but yielding blanks our scene (HUD
        mode is attached-but-idle *with a blank scene*), so the whole load —
        seconds normally, up to playback_timeout when a stream stalls —
        rendered as an empty window with no way to tell loading from failed.
        The window is now held for the spinner and handed over once there is
        a picture to hand it to.
        """
        item = {"Id": "m1", "Name": "Alpha", "Type": "Movie"}
        self.b._play(item, "srv1", offset_ticks=123)
        self.assertFalse(self.b._browsing, "browser should leave browse mode")
        self.assertIsNotNone(self.b.load.starting, "no loading state to render")
        self.assertEqual(self.ctl.left, 0,
                         "the window was handed over before there was a "
                         "picture to hand it to")
        self.assertEqual(self.ctl.played, [("m1", "srv1", 123)])

        self.b.on_playstate({"stopped": False, "position": 0, "duration": 10})
        self.assertIsNone(self.b.load.starting)
        self.assertEqual(self.ctl.left, 1)     # OSC handed back, now

    def test_yielded_build_is_empty(self):
        self.b._browsing = False
        nodes, _h = build_scene(self.b)
        # No strip overlays / chrome while yielded to the video + OSC.
        self.assertNotIn("img", types(nodes))
        self.assertNotIn("nav-home", ids(nodes))

    def test_playstate_stopped_returns_to_browse(self):
        self.b._browsing = False
        self.b.on_playstate({"stopped": True})
        self.assertTrue(self.b._browsing)
        self.assertEqual(self.ctl.entered, 1)   # took the window + OSC off

    def test_playstate_playing_keeps_yielded(self):
        self.b._browsing = True
        self.b.on_playstate({"stopped": False, "position": 5})
        self.assertFalse(self.b._browsing)

    def test_enter_browse_calls_controller(self):
        self.b.enter_browse()
        self.assertTrue(self.b._browsing)
        self.assertGreaterEqual(self.ctl.entered, 1)

    def test_minimize_releases_the_window_and_survives_a_cast(self):
        """"Minimized" is a player state (playback_abort + no force_window),
        not a hidden window: a cast while minimized must return to minimized
        when it ends, not pop the library open."""
        self.b.minimize()
        self.assertTrue(self.b.minimized)
        self.assertFalse(self.b._browsing)
        self.assertEqual(self.ctl.minimized, 1)

        self.b.on_playstate({"stopped": False, "is_audio": False})
        self.b.on_playstate({"stopped": True})
        self.assertTrue(self.b.minimized, "cast ended -> back to minimized")
        self.assertFalse(self.b._browsing)

    def test_detaching_frees_the_tile_cache(self):
        """mpv going away (idle-quit) must drop the composited bitmaps: on
        libmpv they are in-process buffers the dead mpv read by address, so
        holding them leaks the memory the quit was meant to free."""
        b = MpvtkBrowser(app=None, source=FakeSource(), controller=self.ctl)
        b.route["_data"] = {"libraries": b.source.libraries, "rows": []}
        build_scene(b)
        self.assertGreater(len(b.strips._cache), 0)
        b.strips.clear()
        self.assertEqual(len(b.strips._cache), 0)

    def test_app_can_be_swapped_and_rebuilt(self):
        """After an idle-quit the browser is pointed at a new MpvtkApp; its
        route stack and data survive, and invalidate() is a no-op while
        detached rather than a crash."""
        class FakeApp:
            def __init__(self):
                self.invalidated = 0

            def invalidate(self):
                self.invalidated += 1

            def set_active(self, on):
                pass

        b = MpvtkBrowser(app=FakeApp(), source=FakeSource(),
                         controller=self.ctl)
        b.navigate({"kind": "grid", "server": "srv1", "parent_id": "lib1",
                    "title": "Movies"})
        stack = list(b.nav_stack)

        b.app = None            # detached: mpv is gone
        b.invalidate()          # must not raise

        b.app = FakeApp()       # re-attached to the new handle
        b.invalidate()
        self.assertEqual(b.app.invalidated, 1)
        self.assertEqual(b.nav_stack, stack)

    def test_enter_browse_clears_minimized(self):
        self.b.minimize()
        self.b.enter_browse()
        self.assertFalse(self.b.minimized)
        self.assertTrue(self.b._browsing)

    def test_a_yield_landing_mid_enter_browse_wins(self):
        """Opened from the tray while a cast starts into the closed window,
        the controller call waits for mpv to be built -- behind the start --
        and the film's first playstate yields the window meanwhile.
        Re-activating the renderer after that put its forced mouse bindings
        over the film. docs/mpv-backends.md section 8."""
        class FakeApp:
            def __init__(self):
                self.active = []

            def invalidate(self):
                pass

            def set_active(self, on):
                self.active.append(on)

        app = FakeApp()
        self.ctl.playing_item_id = lambda: "m1"
        b = MpvtkBrowser(app=app, source=FakeSource(), controller=self.ctl)
        b.minimize()
        film = {"stopped": False, "is_audio": False, "id": "m1",
                "position": 0, "duration": 10}
        self.ctl.on_browse_enter = lambda page: b.on_playstate(film)
        b.enter_browse()
        self.assertFalse(b._browsing)
        self.assertEqual(app.active[-1], False,
                         "renderer re-activated over the film: %r"
                         % app.active)

    def _declined_over_a_film(self):
        """Minimized, a cast's first playstate lands (a no-op yield, the
        window is not ours), THEN Open Library: the gateway finds the film
        when it gets mpv's lock and declines, with no yield inside the
        call."""
        class FakeApp:
            def __init__(self):
                self.active = []

            def invalidate(self):
                pass

            def set_active(self, on):
                self.active.append(on)

        app = FakeApp()
        self.ctl.playing_item_id = lambda: "m1"
        b = MpvtkBrowser(app=app, source=FakeSource(), controller=self.ctl)
        b.minimize()
        b.on_playstate({"stopped": False, "is_audio": False, "id": "m1",
                        "position": 0, "duration": 10})
        self.ctl.on_browse_enter = lambda page: False
        b.enter_browse()
        return b, app

    def test_a_declined_enter_browse_leaves_the_film_alone(self):
        b, app = self._declined_over_a_film()
        self.assertFalse(b._browsing,
                         "the browser thinks it is browsing over the film")
        self.assertNotEqual(app.active[-1:], [True],
                            "renderer re-activated over the film: %r"
                            % app.active)

    def test_a_declined_enter_browse_opens_the_library_after_the_film(self):
        """Remembered, not forgotten ([iw]: a preference, not a ruling to
        work around): when the film ends the library opens rather than the
        app going back to the tray."""
        b, _app = self._declined_over_a_film()
        self.assertFalse(b.minimized)
        entered = []
        b.enter_browse = lambda: entered.append(1)
        b.on_playstate({"stopped": True})
        self.assertEqual(entered, [1])

    def test_a_declined_enter_browse_leaves_no_key_claimed(self):
        """A claim that landed while the gateway waited outlives the decline
        otherwise: a forced binding over the film's own, as in _yield."""
        class FakeApp:
            claimed = ()

            def invalidate(self):
                pass

            def set_active(self, on):
                pass

            def claim_keys(self, keys=()):
                self.claimed = tuple(keys)

        app = FakeApp()
        self.ctl.playing_item_id = lambda: "m1"
        b = MpvtkBrowser(app=app, source=FakeSource(), controller=self.ctl)
        b.minimize()
        b.on_playstate({"stopped": False, "is_audio": False, "id": "m1",
                        "position": 0, "duration": 10})

        def declined(page):
            app.claim_keys(("SPACE",))
            return False

        self.ctl.on_browse_enter = declined
        b.enter_browse()
        self.assertFalse(b._browsing)
        self.assertEqual(app.claimed, (),
                         "a page key stayed claimed over the film")

    def test_stop_while_not_minimized_still_opens_the_browser(self):
        self.b._browsing = False
        self.b.on_playstate({"stopped": True})
        self.assertTrue(self.b._browsing)
        self.assertFalse(self.b.minimized)

    def test_yield_suspends_the_renderer(self):
        """An empty scene is not enough to hand input to the OSC — the
        renderer's forced mouse/wheel bindings have to be unbound too."""
        class FakeApp:
            def __init__(self):
                self.active = []

            def invalidate(self):
                pass

            def set_active(self, on):
                self.active.append(on)

        app = FakeApp()
        b = MpvtkBrowser(app=app, source=FakeSource(), controller=self.ctl)
        b._play({"Id": "m1", "Name": "A", "Type": "Movie"}, "srv1")
        # Suspension waits for the handoff: while the load is in flight the
        # renderer must stay up, because it is drawing the spinner.
        self.assertEqual(app.active, [])
        b.on_playstate({"stopped": False, "position": 0, "duration": 10})
        self.assertEqual(app.active[-1], False)
        b.on_playstate({"stopped": True})
        self.assertEqual(app.active[-1], True)

    def test_set_source_repopulates_and_resets_home(self):
        b = MpvtkBrowser(app=None, source=FakeSource())
        b.navigate({"kind": "grid", "parent_id": "lib1"})
        b.set_source(FakeSource(), server_uuid="srv1")
        self.assertEqual(b.server, "srv1")
        self.assertEqual(b.route["kind"], "home")
        self.assertEqual(len(b.nav_stack), 1)

    def test_a_reconnect_does_not_yank_you_back_to_home(self):
        """on_server_connected fires from the websocket redial loop, the
        cast-recovery path and the periodic health check — arbitrary moments
        mid-session. Resetting the nav stack there threw the user out of
        whatever they were reading every time a flaky server bounced."""
        b = MpvtkBrowser(app=None, source=FakeSource())
        b._pool = _SyncPool()
        b.server = "srv1"
        b.navigate({"kind": "grid", "server": "srv1", "parent_id": "lib1",
                    "title": "Movies"})
        b.set_source(FakeSource(), server_uuid="srv1", keep_place=True)
        self.assertEqual(b.route["kind"], "grid",
                         "a reconnect reset the user to Home")
        self.assertEqual(b.route.get("parent_id"), "lib1")

    def test_a_reconnect_still_refreshes_the_page_it_kept(self):
        """Keeping your place is only useful if the page re-reads from the
        new source — otherwise it shows whatever the dead one returned."""
        b = MpvtkBrowser(app=None, source=FakeSource())
        b._pool = _SyncPool()
        b.server = "srv1"
        b.navigate({"kind": "grid", "server": "srv1", "parent_id": "lib1",
                    "title": "Movies"})
        b.route.pop("_items", None)
        b.set_source(FakeSource(), server_uuid="srv1", keep_place=True)
        self.assertIsNotNone(b.route.get("_items"),
                             "the kept page was never reloaded")

    def test_keeping_your_place_falls_back_when_the_server_is_gone(self):
        """The page belongs to a server the new source does not have — the
        only sane destination is Home."""
        b = MpvtkBrowser(app=None, source=FakeSource())
        b._pool = _SyncPool()
        b.server = "srv1"
        b.navigate({"kind": "grid", "server": "gone", "parent_id": "lib1"})
        b.set_source(FakeSource(), server_uuid="srv1", keep_place=True)
        self.assertEqual(b.route["kind"], "home")

    def test_a_deliberate_switch_still_resets(self):
        """Signing in, unlocking or going offline are user actions; those
        should land on Home."""
        b = MpvtkBrowser(app=None, source=FakeSource())
        b._pool = _SyncPool()
        b.navigate({"kind": "grid", "server": "srv1", "parent_id": "lib1"})
        b.set_source(FakeSource(), server_uuid="srv1")
        self.assertEqual(b.route["kind"], "home")

class TestDoubleClickToPlay(unittest.TestCase):
    """In a selectable list the row click selects, so the only way to play
    was the small arrow in the first column. Double-click is what every
    media app does — and Table has carried an unused on_dbl since it was
    written."""

    def setUp(self):
        self.ctl = FakeController()
        self.b = MpvtkBrowser(app=None, source=FakeSource(),
                              controller=self.ctl)
        self.b._pool = _SyncPool()
        self.b._size = (1280, 720)

    def _queue(self):
        self.b._open_queue()
        return build_scene(self.b)

    def test_double_clicking_a_queue_row_jumps_to_it(self):
        _nodes, h = self._queue()
        self.assertIn("dbl", h["q-1"], "no double-click on a queue row")
        h["q-1"]["dbl"]()
        self.assertIn("skip_to", [c[0] for c in self.ctl.transport])

    def test_a_single_click_still_only_selects(self):
        """Double-click must not come at the cost of the selection model —
        the toolbar's move/remove all work off it."""
        _nodes, h = self._queue()
        h["q-1"]["click"]({"shift": False, "ctrl": False})
        self.assertNotIn("skip_to", [c[0] for c in self.ctl.transport])
        self.assertTrue(editor_page(self.b, self.b.route).selection(), "the click did not select")

    def test_a_non_selectable_list_is_unchanged(self):
        """There the row click already plays; adding a double-click would
        play it twice."""
        node = self.b._track_list(
            [{"Id": "t1", "Name": "T"}], "t", lambda i: None)
        _nodes, h = layout(node, 1280, 720)
        self.assertNotIn("dbl", h.get("t-0", {}))

class TestSyncPlayAcrossServers(unittest.TestCase):
    """The dialog asked one server for groups and showed no idea which one
    you were in: with two accounts signed in half your groups were
    invisible, every group looked equally joinable, and Leave was offered
    even with nothing to leave."""

    GROUPS = [
        {"id": "g1", "name": "Movie Night", "server_uuid": "srv1",
         "server_name": "Home", "participants": ["izzie"]},
        {"id": "g2", "name": "Remote Watch", "server_uuid": "srv2",
         "server_name": "Cabin", "participants": []},
    ]

    def _browser(self, joined=None, groups=None):
        ctl = FakeController()
        self.asked = []
        groups = self.GROUPS if groups is None else groups
        ctl.get_sync_groups = lambda srv=None: (self.asked.append(srv)
                                                or list(groups))
        ctl.sync_state = lambda: joined
        b = MpvtkBrowser(app=None, source=FakeSource(), controller=ctl)
        b._pool = _SyncPool()
        b.server = "srv1"
        self.ctl = b.controller
        b._open_syncplay()
        return b

    def _nodes(self, b):
        return layout(b._dialog(), 1280, 720)

    def test_it_asks_every_server_not_just_the_selected_one(self):
        self._browser()
        self.assertEqual(self.asked, [None],
                         "groups were fetched for one server only")

    def test_groups_from_other_servers_are_listed(self):
        b = self._browser()
        nodes, _h = self._nodes(b)
        texts = " ".join(n.get("text") or "" for n in nodes)
        self.assertIn("Movie Night", texts)
        self.assertIn("Remote Watch", texts)

    def test_a_group_says_which_server_it_is_on(self):
        b = self._browser()
        nodes, _h = self._nodes(b)
        texts = " ".join(n.get("text") or "" for n in nodes)
        self.assertIn("Cabin", texts)

    def test_one_server_does_not_label_every_row(self):
        """Noise when it disambiguates nothing."""
        b = self._browser(groups=[self.GROUPS[0]])
        nodes, _h = self._nodes(b)
        texts = " ".join(n.get("text") or "" for n in nodes)
        self.assertNotIn("Home", texts)

    def test_joining_a_remote_group_uses_that_groups_server(self):
        """The click handler passed self.server for every row, so joining a
        group on the other server sent the join to the wrong one."""
        b = self._browser()
        _nodes, h = self._nodes(b)
        h["sp-join-1"]["click"]()
        joins = [c for c in self.ctl.transport if c[0] == "sync_join"]
        self.assertEqual(joins[-1][1][0], "srv2")

    def test_the_joined_group_is_marked(self):
        b = self._browser(joined={"group_id": "g2", "server_uuid": "srv2"})
        nodes, _h = self._nodes(b)
        texts = " ".join(n.get("text") or "" for n in nodes)
        self.assertIn("joined", texts.lower())

    def test_clicking_the_joined_group_does_not_rejoin(self):
        b = self._browser(joined={"group_id": "g2", "server_uuid": "srv2"})
        _nodes, h = self._nodes(b)
        h["sp-join-1"]["click"]()
        self.assertEqual([c for c in self.ctl.transport
                          if c[0] == "sync_join"], [])

    def test_leave_is_offered_only_when_there_is_something_to_leave(self):
        b = self._browser()
        self.assertNotIn("sp-leave", ids(self._nodes(b)[0]))
        b = self._browser(joined={"group_id": "g1", "server_uuid": "srv1"})
        self.assertIn("sp-leave", ids(self._nodes(b)[0]))

    def test_leave_goes_to_the_server_the_group_is_on(self):
        b = self._browser(joined={"group_id": "g2", "server_uuid": "srv2"})
        _nodes, h = self._nodes(b)
        h["sp-leave"]["click"]()
        leaves = [c for c in self.ctl.transport if c[0] == "sync_leave"]
        self.assertEqual(leaves[-1][1][0], "srv2")

class TestQueueView(unittest.TestCase):
    def setUp(self):
        self.ctl = FakeController()
        self.b = MpvtkBrowser(app=None, source=FakeSource(),
                              controller=self.ctl)
        self.b._pool = _SyncPool()

    def test_queue_renders_entries_with_current(self):
        self.b._open_queue()
        nodes, handlers = build_scene(self.b)
        self.assertEqual(self.b.route["kind"], "queue")
        self.assertIn("q-0", ids(nodes))
        # Same toolbar-driven shape as the playlist editor.
        for nid in ("q-top", "q-up", "q-down", "q-bottom", "q-remove"):
            self.assertIn(nid, ids(nodes))

    def test_queue_row_play_skips(self):
        self.b._open_queue()
        _n, handlers = build_scene(self.b)
        handlers["q-play-0"]["click"]()
        self.assertIn("skip_to", [c[0] for c in self.ctl.transport])

    def test_queue_reorder(self):
        self.b._open_queue()
        route = self.b.route
        first = route["_data"]["entries"][0]["pid"]
        editor_page(self.b, route).click_row(0, None)
        editor_page(self.b, route)._move("down")
        self.assertEqual(route["_data"]["entries"][1]["pid"], first)
        self.assertIn("queue_reorder", [c[0] for c in self.ctl.transport])

    def test_queue_shift_select_then_block_move(self):
        self.b._open_queue()
        route = self.b.route
        pids = [e["pid"] for e in route["_data"]["entries"]]
        _n, h = build_scene(self.b)
        h["q-0"]["click"]({})
        h["q-1"]["click"]({"shift": True})
        self.assertEqual(route["_sel"], {0, 1})
        editor_page(self.b, route)._move("bottom")
        self.assertEqual([e["pid"] for e in route["_data"]["entries"]],
                         [pids[2], pids[0], pids[1]])

    def test_queue_remove_calls_controller_and_refreshes(self):
        self.b._open_queue()
        route = self.b.route
        _n, h = build_scene(self.b)
        h["q-0"]["click"]({})
        h["q-remove"]["click"]()
        self.assertIn("queue_remove",
                      [c[0] for c in getattr(self.ctl, "transport", [])])

class TestNowPlaying(unittest.TestCase):
    def setUp(self):
        self.ctl = FakeController()
        self.b = MpvtkBrowser(app=None, source=FakeSource(),
                              controller=self.ctl)

    def test_audio_play_keeps_browsing_and_shows_bar(self):
        self.b._play_list(["t1", "t2"], "srv1", 0, audio=True)
        self.assertTrue(self.b._browsing, "audio must not yield the window")
        self.assertIsNotNone(self.b._now_playing)

    def test_video_play_yields(self):
        self.b._play({"Id": "m1", "Type": "Movie"}, "srv1")
        self.assertFalse(self.b._browsing)
        self.assertIsNone(self.b._now_playing)

    def test_playstate_audio_populates_bar(self):
        self.b.on_playstate({"stopped": False, "is_audio": True,
                             "title": "Song", "artist": "Band",
                             "position": 65, "duration": 200, "paused": False})
        self.assertTrue(self.b._browsing)
        nodes, handlers = build_scene(self.b)
        self.assertIn("np-pp", ids(nodes))
        self.assertIn("np-stop", ids(nodes))
        # transport wired to the controller
        handlers["np-pp"]["click"]()
        handlers["np-next"]["click"]()
        names = [c[0] for c in getattr(self.ctl, "transport", [])]
        self.assertIn("toggle_pause", names)
        self.assertIn("next", names)

    def test_playstate_stopped_clears_bar(self):
        self.b.on_playstate({"stopped": False, "is_audio": True,
                             "title": "S", "duration": 10, "position": 1})
        self.b.on_playstate({"stopped": True})
        self.assertIsNone(self.b._now_playing)
        nodes, _h = build_scene(self.b)
        self.assertNotIn("np-pp", ids(nodes))

    def test_bar_controls_seek_volume_repeat_favorite(self):
        self.b.on_playstate({"stopped": False, "is_audio": True, "title": "S",
                             "position": 10, "duration": 100, "volume": 50})
        nodes, h = build_scene(self.b)
        for nid in ("np-seek", "np-vol", "np-repeat", "np-fav"):
            self.assertIn(nid, ids(nodes))
        # seek is commit-only (fires when the drag gesture ends); volume
        # stays live on change
        # Dragging must not seek. Asserted by driving the drag, not by the
        # absence of a change handler — there is one now, and it only moves
        # the elapsed clock.
        h["np-seek"]["change"](42)
        self.assertNotIn("seek", [c[0] for c in self.ctl.transport],
                         "np-seek live-seeks while dragging")
        h["np-seek"]["commit"](42)
        h["np-vol"]["change"](30)
        h["np-repeat"]["click"]()
        h["np-fav"]["click"]()
        names = [c[0] for c in getattr(self.ctl, "transport", [])]
        for n in ("seek", "set_volume", "set_repeat", "toggle_favorite"):
            self.assertIn(n, names)

    def test_the_volume_bar_follows_the_player(self):
        """The renderer keeps a slider's first value per id unless the node
        is `force` (jellyfin_mpv_shim/mpvtk/GUIDE.md). The bar is first
        drawn from the "Loading..." placeholder, which has no volume, so an
        unforced bar stayed at 100 over the saved music volume, and never
        followed a volume key or MPRIS either."""
        self.b._start(audio=True)
        for vol in (40, 70, 25):
            self.b.on_playstate({"stopped": False, "is_audio": True,
                                 "title": "S", "position": 1,
                                 "duration": 100, "volume": vol})
            nodes, _h = build_scene(self.b)
            bar = [n for n in nodes if n.get("id") == "np-vol"][0]
            self.assertEqual((bar["value"], bar.get("force")), (vol, True))

    def test_dragging_the_volume_does_not_notify_until_release(self):
        """set_volume wakes the timeline thread, which posts progress to the
        server. on_change fires per mouse-move, so a single drag across the
        bar was a burst of round trips for a setting the server does not
        even track. Live for audible feedback, notify once on release."""
        self.b.on_playstate({"stopped": False, "is_audio": True, "title": "S",
                             "position": 10, "duration": 100, "volume": 50})
        _nodes, h = build_scene(self.b)
        for v in (40, 30, 20):
            h["np-vol"]["change"](v)
        vols = [c for c in self.ctl.transport_kw if c[0] == "set_volume"]
        self.assertEqual(len(vols), 3, "the drag was not applied live")
        self.assertTrue(all(c[2].get("notify") is False for c in vols),
                        "a mid-drag volume change notified: %r" % (vols,))

        h["np-vol"]["commit"](20)
        released = [c for c in self.ctl.transport_kw
                    if c[0] == "set_volume" and c[2].get("notify") is not False]
        self.assertEqual(len(released), 1,
                         "releasing the slider did not notify exactly once")

    def _elapsed(self, nodes):
        """The elapsed-time text, left of the seek bar."""
        seek = [n for n in nodes if n.get("id") == "np-seek"][0]
        clocks = [n for n in nodes if n["t"] == "text"
                  and ":" in (n.get("text") or "")
                  and n["x"] < seek["x"]]
        self.assertTrue(clocks, "no elapsed clock")
        return clocks[-1]["text"]

    def test_the_clock_follows_the_handle_while_scrubbing(self):
        """It sat frozen at the playhead for the whole gesture — the one
        moment it is actually being read."""
        self.b.on_playstate({"stopped": False, "is_audio": True, "title": "S",
                             "position": 10, "duration": 600})
        nodes, h = build_scene(self.b)
        self.assertEqual(self._elapsed(nodes), "0:10")
        h["np-seek"]["change"](305)
        nodes, _h = build_scene(self.b)
        self.assertEqual(self._elapsed(nodes), "5:05",
                         "the clock ignored the drag")

    def test_releasing_hands_the_clock_back_to_the_playhead(self):
        self.b.on_playstate({"stopped": False, "is_audio": True, "title": "S",
                             "position": 10, "duration": 600})
        _nodes, h = build_scene(self.b)
        h["np-seek"]["change"](305)
        h["np-seek"]["commit"](305)
        nodes, _h = build_scene(self.b)
        self.assertEqual(self._elapsed(nodes), "0:10",
                         "the clock stayed stuck on the drag target")

    def test_cancelling_a_drag_also_hands_it_back(self):
        self.b.on_playstate({"stopped": False, "is_audio": True, "title": "S",
                             "position": 10, "duration": 600})
        _nodes, h = build_scene(self.b)
        h["np-seek"]["change"](305)
        h["np-seek"]["cancel"]()
        nodes, _h = build_scene(self.b)
        self.assertEqual(self._elapsed(nodes), "0:10")
        self.assertNotIn("seek", [c[0] for c in self.ctl.transport],
                         "a cancelled drag seeked anyway")

    def test_a_drag_survives_the_one_second_ticker(self):
        """The now-playing ticker pushes a playstate every second. Clearing
        the pending drag on any playstate would cancel it a second in."""
        self.b.on_playstate({"stopped": False, "is_audio": True, "id": "t1",
                             "title": "S", "position": 10, "duration": 600})
        _nodes, h = build_scene(self.b)
        h["np-seek"]["change"](305)
        self.b.on_playstate({"stopped": False, "is_audio": True, "id": "t1",
                             "title": "S", "position": 11, "duration": 600})
        nodes, _h = build_scene(self.b)
        self.assertEqual(self._elapsed(nodes), "5:05",
                         "a ticker update cancelled the drag")

    def test_a_drag_does_not_outlive_its_track(self):
        """The renderer sends no cancel when a dragged slider just leaves
        the scene (queue ended, window yielded), so the pending value stuck
        and pinned the clock for every later track."""
        self.b.on_playstate({"stopped": False, "is_audio": True, "id": "t1",
                             "title": "S", "position": 10, "duration": 600})
        _nodes, h = build_scene(self.b)
        h["np-seek"]["change"](305)
        self.b.on_playstate({"stopped": False, "is_audio": True, "id": "t2",
                             "title": "Next", "position": 3, "duration": 400})
        nodes, _h = build_scene(self.b)
        self.assertEqual(self._elapsed(nodes), "0:03",
                         "the next track's clock was stuck on the old drag")

    def test_a_drag_does_not_outlive_playback(self):
        self.b.on_playstate({"stopped": False, "is_audio": True, "id": "t1",
                             "title": "S", "position": 10, "duration": 600})
        _nodes, h = build_scene(self.b)
        h["np-seek"]["change"](305)
        self.b.on_playstate({"stopped": True})
        self.assertIsNone(self.b._np_scrub)

    def test_every_control_in_the_bar_names_itself(self):
        """The bar is icon-only end to end, and had no tooltips at all —
        the playback HUD has had them since it shipped."""
        self.b.on_playstate({"stopped": False, "is_audio": True, "title": "S",
                             "position": 10, "duration": 100, "volume": 50})
        nodes, _h = build_scene(self.b)
        untipped = [n["id"] for n in nodes
                    if str(n.get("id", "")).startswith("np-")
                    and n["id"] != "np-seek" and not n.get("tip")]
        self.assertEqual(untipped, [], "controls with no tooltip")

    def test_video_playstate_yields_no_bar(self):
        self.b.on_playstate({"stopped": False, "is_audio": False,
                             "title": "Movie", "position": 5, "duration": 100})
        self.assertFalse(self.b._browsing)
        self.assertIsNone(self.b._now_playing)

class TestCastRow(unittest.TestCase):
    """Cast was filtered to Actor/Director/Writer, dropping Producer,
    GuestStar and Composer, and mutated the shared DTOs in place."""

    def setUp(self):
        self.b = MpvtkBrowser(app=None, source=FakeSource())

    def test_every_credited_role_is_kept(self):
        people = [{"Id": "p1", "Name": "A", "Type": "Actor", "Role": "Hero"},
                  {"Id": "p2", "Name": "B", "Type": "Producer"},
                  {"Id": "p3", "Name": "C", "Type": "Composer"}]
        self.assertIsNotNone(self.b._people_row(people, "srv1"))
        # the source list is untouched
        self.assertEqual([p["Type"] for p in people],
                         ["Actor", "Producer", "Composer"])

    def test_no_people_means_no_row(self):
        self.assertIsNone(self.b._people_row([], "srv1"))

class TestQueueSkipAndHighlight(unittest.TestCase):
    """The queue's play button passes a PlaylistItemId, and its highlight
    has to follow the track actually playing."""

    def setUp(self):
        self.ctl = FakeController()
        self.skipped = []
        self.ctl.skip_to = lambda key: self.skipped.append(key)
        self.b = MpvtkBrowser(app=None, source=FakeSource(),
                              controller=self.ctl)
        self.b._pool = _SyncPool()
        self.entries = [
            {"item": {"Id": "a", "Name": "One", "Type": "Audio"},
             "pid": "playlistItem1"},
            {"item": {"Id": "b", "Name": "Two", "Type": "Audio"},
             "pid": "playlistItem2"},
        ]
        self.b.nav_stack = [{"kind": "queue", "server": "srv1",
                             "_data": {"entries": self.entries,
                                       "current_id": "a"}}]

    def test_the_row_play_button_skips_to_that_entry(self):
        _n, h = build_scene(self.b)
        self.assertIn("q-play-1", h, "no per-row play button")
        h["q-play-1"]["click"]()
        self.assertEqual(self.skipped, ["playlistItem2"])

    def test_the_highlight_follows_the_playing_track(self):
        self.b.on_playstate({"stopped": False, "is_audio": True, "id": "b"})
        self.assertEqual(self.b.route["_data"]["current_id"], "b")

    def test_the_highlight_clears_when_playback_stops(self):
        # What the player answers once it has stopped: a stop re-reads it.
        self.ctl.get_queue = lambda: {"items": [], "current_id": None}
        self.b.on_playstate({"stopped": True})
        self.assertIsNone(self.b.route["_data"]["current_id"])

    def test_other_routes_are_untouched(self):
        self.b.nav_stack = [{"kind": "home", "server": "srv1"}]
        self.b.on_playstate({"stopped": False, "is_audio": True, "id": "b"})
        # no crash, nothing to sync
        self.assertEqual(self.b.route["kind"], "home")

    def test_the_play_glyph_is_centred_in_its_button(self):
        """align centres on the cross axis only; without justify the glyph
        sat against the button's left edge."""
        from jellyfin_mpv_shim.mpvtk.widgets import Column

        nodes, _h = layout(Column([self.b._track_list(
            [e["item"] for e in self.entries], "q",
            on_play=lambda i: None, on_select=lambda i, m: None,
            scroll_id="queue")]), 1000, 720)
        btn = next(n for n in nodes if n.get("id") == "q-play-0")
        icon = next(n for n in nodes if n["t"] == "icon")
        lead = icon["x"] - btn["x"]
        trail = (btn["x"] + btn["w"]) - (icon["x"] + icon["w"])
        self.assertAlmostEqual(lead, trail, delta=1.0)

class TestQueueFollowsThePlayer(unittest.TestCase):
    """The queue page is a snapshot of the player's queue, read when the
    route opened. When playback ended underneath it -- a paused stream the
    server dropped -- the rows stayed, and pressing one did nothing: the
    player had no queue left to skip within (a user report)."""

    def setUp(self):
        self.ctl = FakeController()
        self.reads = []
        real = self.ctl.get_queue
        self.ctl.get_queue = lambda: (self.reads.append(1) or real())
        self.b = MpvtkBrowser(app=None, source=FakeSource(),
                              controller=self.ctl)
        self.b._pool = _SyncPool()
        self.b.server = "srv1"
        self.b.nav_stack = [{"kind": "queue", "server": "srv1", "_data": {
            "entries": [{"item": {"Id": "a", "Name": "One"}, "pid": "pa"},
                        {"item": {"Id": "b", "Name": "Two"}, "pid": "pb"}],
            "current_id": "a", "queue_rev": 7}}]

    def pids(self):
        return [e["pid"] for e in self.b.route["_data"]["entries"]]

    def answer(self, pids, rev):
        """What the player hands back on the next read."""
        def get_queue():
            self.reads.append(1)
            return {"items": [{"id": p[1:], "playlist_item_id": p}
                              for p in pids],
                    "current_id": "a", "queue_rev": rev}
        self.ctl.get_queue = get_queue

    def playing(self, rev, item="a"):
        self.b.on_playstate({"stopped": False, "is_audio": True,
                             "id": item, "queue_rev": rev})

    def test_a_stop_re_reads_the_queue(self):
        self.b.on_playstate({"stopped": True})
        self.assertTrue(self.reads, "the queue was not re-read on a stop")
        self.assertEqual(self.pids(), ["p0", "p1", "p2"])

    def test_a_queue_changed_under_the_same_item_re_reads_it(self):
        """Play Next from a phone, or a SyncPlay update: the playing item
        does not change, and the page used to go on showing the old rows
        until the next track (review finding F11)."""
        self.answer(["pa", "px", "pb"], 8)
        self.playing(8)
        self.assertEqual(self.pids(), ["pa", "px", "pb"])

    def test_steady_playstates_do_not_re_read(self):
        """The now-playing ticker pushes one a second, track changes
        included: moving through the queue keeps its revision."""
        for item in ("a", "b", "b", "a"):
            self.playing(7, item)
        self.assertEqual(self.reads, [])
        self.assertEqual(self.b.route["_data"]["current_id"], "a")

    def test_one_change_is_one_re_read(self):
        """After the re-read the page holds the new revision, so the ticker
        that follows does not keep re-reading."""
        self.answer(["pa", "pb", "py"], 8)
        for _ in range(4):
            self.playing(8)
        self.assertEqual(len(self.reads), 1)
        self.assertEqual(self.b.route["_data"]["queue_rev"], 8)

    def test_a_re_read_keeps_the_selection_on_the_same_entries(self):
        """The selection is row numbers. An entry inserted above it used to
        leave it pointing one row up (review finding F4)."""
        route = self.b.route
        route["_sel"], route["_anchor"] = {1}, 1        # "pb"
        drawn = []
        self.b.invalidate = lambda: drawn.append(1)
        self.answer(["px", "pa", "pb"], 8)
        self.playing(8)
        self.assertEqual(route["_sel"], {2})
        self.assertEqual(route["_anchor"], 2)
        self.assertTrue(drawn, "the re-read asked for no repaint")

    def test_an_entry_that_left_drops_out_of_the_selection(self):
        route = self.b.route
        route["_sel"], route["_anchor"] = {0, 1}, 1
        self.answer(["pa"], 8)
        self.playing(8)
        self.assertEqual(route["_sel"], {0})
        self.assertIsNone(route["_anchor"])

    def test_a_move_keeps_its_block_through_its_own_re_read(self):
        """The page's own Up moves the revision too, so the next tick
        re-reads it -- and must not drop the block the move kept selected."""
        route = self.b.route
        route["_sel"] = {1}
        _n, h = build_scene(self.b)
        h["q-up"]["click"]()
        self.assertEqual(route["_sel"], {0})
        self.answer(["pb", "pa"], 8)          # what the player now holds
        self.playing(8)
        self.assertEqual(self.pids(), ["pb", "pa"])
        self.assertEqual(route["_sel"], {0})

    def test_a_click_after_playback_stopped_says_so(self):
        self.ctl.playing_item_id = lambda: None
        _n, h = build_scene(self.b)
        h["q-play-1"]["click"]()
        self.assertNotIn("skip_to", [c[0] for c in self.ctl.transport])
        self.assertIn("stopped", self.b.status.lower())

    def test_a_click_while_playing_skips(self):
        self.ctl.playing_item_id = lambda: "a"
        _n, h = build_scene(self.b)
        h["q-play-1"]["click"]()
        self.assertIn(("skip_to", ("pb",)), self.ctl.transport)


class TestQueueShuffle(unittest.TestCase):
    """Shuffle on the queue page shuffles what is still to come. The player
    decides which entry is playing (`PlayerManager.queue_shuffle_upcoming`,
    tests/test_queue_revision.py): the page's copy went stale on the first
    track change and shuffled the playing track away (review finding F1)."""

    def setUp(self):
        self.ctl = FakeController()
        self.reads = []
        real = self.ctl.get_queue
        self.ctl.get_queue = lambda: (self.reads.append(1) or real())
        self.b = MpvtkBrowser(app=None, source=FakeSource(),
                              controller=self.ctl)
        self.b._pool = _SyncPool()
        self.b.server = "srv1"
        entries = [{"item": {"Id": i, "Name": i}, "pid": "p" + i}
                   for i in "abcde"]
        self.route = {"kind": "queue", "server": "srv1", "_sel": {0},
                      "_data": {"entries": entries, "current_id": "b",
                                "queue_rev": 1}}
        self.b.nav_stack = [self.route]

    def shuffle(self):
        _n, h = build_scene(self.b)
        h["q-shuffle"]["click"]()

    def test_the_player_shuffles_and_the_page_re_reads(self):
        self.shuffle()
        self.assertIn(("queue_shuffle_upcoming", ()), self.ctl.transport)
        self.assertNotIn("queue_reorder", [c[0] for c in self.ctl.transport])
        self.assertTrue(self.reads, "the shuffled order was not read back")

    def test_a_refused_shuffle_says_so_and_changes_nothing(self):
        def boom():
            raise RuntimeError("nope")
        self.ctl.queue_shuffle_upcoming = boom
        self.shuffle()
        self.assertEqual([e["pid"] for e in self.route["_data"]["entries"]],
                         ["pa", "pb", "pc", "pd", "pe"])
        self.assertIn("could not", self.b.status.lower())

    def test_no_player_no_call(self):
        self.b.controller = None
        self.shuffle()
        self.assertNotIn("queue_shuffle_upcoming",
                         [c[0] for c in self.ctl.transport])


class TestQueueLookup(unittest.TestCase):
    """skip_to resolves a queue entry through Media.get_from_key. It
    matched on item Id only, but the queue view addresses entries by
    PlaylistItemId — so every skip from the queue silently did nothing."""

    def _media(self):
        import sys

        sys.argv = [sys.argv[0]]
        from jellyfin_mpv_shim.media import Media

        m = Media.__new__(Media)
        m.queue_rev = 0   # passed on by get_next/get_prev/get_from_key
        m.client = None
        m.user_id = None
        m.seq = 0
        m.queue = [{"Id": "a", "PlaylistItemId": "pi1"},
                   {"Id": "b", "PlaylistItemId": "pi2"},
                   {"Id": "a", "PlaylistItemId": "pi3"}]
        return m

    def test_it_resolves_a_playlist_item_id(self):
        found = self._media().get_from_key("pi2")
        self.assertIsNotNone(found, "PlaylistItemId did not resolve")
        self.assertEqual(found.seq, 1)

    def test_a_duplicate_item_resolves_to_the_right_entry(self):
        """Two copies of the same track: the PlaylistItemId picks which."""
        found = self._media().get_from_key("pi3")
        self.assertEqual(found.seq, 2)

    def test_it_still_resolves_a_bare_item_id(self):
        """The websocket remote and the Tk browser address entries by Id."""
        found = self._media().get_from_key("b")
        self.assertEqual(found.seq, 1)

    def test_an_unknown_key_is_none(self):
        self.assertIsNone(self._media().get_from_key("nope"))
        self.assertIsNone(self._media().get_from_key(None))

class TestServerSwitchLeavesSyncPlay(unittest.TestCase):
    """SyncPlay is deliberately scoped to the selected server, so leaving
    that server has to leave the group — otherwise it stays joined with no
    way to reach it from this UI."""

    def setUp(self):
        self.ctl = FakeController()
        self.left = []
        self.ctl.sync_leave = lambda srv: self.left.append(srv)
        source = FakeSource()
        # Both servers CONNECTED, which is what these tests are about.
        # `FakeSource` holds one while `FakeController.list_servers` names
        # two -- a real and meaningful state (a saved server that is down),
        # and since the switcher started offering those, picking one means
        # "reconnect it" and never reaches the SyncPlay handover at all.
        source.servers = lambda: [{"uuid": "srv1", "name": "Home"},
                                  {"uuid": "srv2", "name": "Remote"}]
        self.b = MpvtkBrowser(app=None, source=source, controller=self.ctl)
        self.b._pool = _SyncPool()
        self.b.server = "srv1"

    def test_switching_leaves_the_group_on_the_old_server(self):
        self.ctl.sync_active = lambda: True
        self.b._switch_server("srv2")
        self.assertEqual(self.left, ["srv1"])
        self.assertEqual(self.b.server, "srv2")

    def test_no_group_means_no_leave(self):
        self.ctl.sync_active = lambda: False
        self.b._switch_server("srv2")
        self.assertEqual(self.left, [])

    def test_reselecting_the_same_server_is_a_no_op(self):
        self.ctl.sync_active = lambda: True
        self.b._switch_server("srv1")
        self.assertEqual(self.left, [])

    def test_a_failing_check_does_not_block_the_switch(self):
        def boom():
            raise OSError("player gone")

        self.ctl.sync_active = boom
        self.b._switch_server("srv2")
        self.assertEqual(self.b.server, "srv2")

class TestRuntimeIsAClock(unittest.TestCase):
    """"112 min" makes you do the arithmetic to know whether it fits in an
    evening. Tk and jellyfin-web both show h:mm:ss."""

    def test_a_long_runtime_reads_as_a_clock(self):
        b = MpvtkBrowser(app=None, source=FakeSource())
        line = b._meta_line({"RunTimeTicks": 112 * 60 * 10_000_000})
        self.assertIn("1:52:00", line)
        self.assertNotIn("112", line)

    def test_a_short_one_drops_the_hours(self):
        b = MpvtkBrowser(app=None, source=FakeSource())
        self.assertIn("42:00",
                      b._meta_line({"RunTimeTicks": 42 * 60 * 10_000_000}))

class TestQueueRemovalReportsFailure(unittest.TestCase):
    """Every other edit in this UI reports; queue removal went through
    _safe, which logs and returns, so a removal the player refused left the
    rows on screen with no explanation."""

    def _browser(self, remove):
        ctl = FakeController()
        ctl.queue_remove = remove
        b = MpvtkBrowser(app=None, source=FakeSource(), controller=ctl)
        b._pool = _SyncPool()
        route = {"kind": "queue", "server": "srv1", "_sel": {0},
                 "_data": {"entries": [{"item": {"Id": "a"}, "pid": "p1"},
                                       {"item": {"Id": "b"}, "pid": "p2"}],
                           "current_id": "a"}}
        b.nav_stack = [route]
        return b, route

    def test_a_refused_removal_says_so(self):
        def boom(pids):
            raise RuntimeError("nope")
        b, route = self._browser(boom)
        editor_page(b, route)._remove_selected()
        self.assertIn("could not be removed", b.status.lower())

    def test_it_re_reads_the_queue_either_way(self):
        """On failure especially: the rows have to go back to what the
        player really has, not the optimistic list."""
        for label, remove in (("ok", lambda pids: None),
                              ("fails", lambda pids: (_ for _ in ()).throw(
                                  RuntimeError()))):
            with self.subTest(remove=label):
                b, route = self._browser(remove)
                seen = []
                real = b.controller.get_queue
                b.controller.get_queue = lambda: (seen.append(1) or real())
                editor_page(b, route)._remove_selected()
                self.assertTrue(seen, "the queue was never re-read")
                self.assertNotEqual(
                    [e["pid"] for e in route["_data"]["entries"]],
                    ["p1", "p2"],
                    "still showing the pre-removal list")

    def test_a_successful_removal_is_silent(self):
        b, route = self._browser(lambda pids: None)
        editor_page(b, route)._remove_selected()
        self.assertNotIn("could not", b.status.lower())

class TestCastingDoesNotSummonTheBrowser(unittest.TestCase):
    """Browsing on a phone mirrors onto this client. Navigating to what the
    remote is looking at stays on; popping the window open when the browser
    is closed to the tray does not, because idly scrolling a phone would
    otherwise take over the TV. The route is set either way, so the page is
    waiting when the browser is next opened."""

    def setUp(self):
        from jellyfin_mpv_shim.conf import settings
        self.settings = settings
        self._saved = settings.display_mirror_summon
        self.addCleanup(
            lambda: setattr(settings, "display_mirror_summon", self._saved))
        self.ctl = FakeController()
        self.b = MpvtkBrowser(app=None, source=FakeSource(),
                              controller=self.ctl)
        self.b._pool = _SyncPool()
        self.b.server = "srv1"

    def _cast_while_minimized(self):
        self.b._minimized = True
        self.b.display_item("srv1", "m1")

    def test_it_does_not_open_the_window_by_default(self):
        self.settings.display_mirror_summon = False
        self._cast_while_minimized()
        self.assertTrue(self.b._minimized,
                        "casting popped the browser open from the tray")

    def test_the_page_is_still_waiting(self):
        """Not summoning must not mean not mirroring — the whole point is
        that it is already there when you open the browser."""
        self.settings.display_mirror_summon = False
        self._cast_while_minimized()
        self.assertEqual(self.b.route.get("item_id"), "m1")

    def test_it_opens_the_window_when_opted_in(self):
        self.settings.display_mirror_summon = True
        self._cast_while_minimized()
        self.assertFalse(self.b._minimized,
                         "opting in did not wake the browser")

    def test_an_open_browser_still_follows_the_remote(self):
        """Only the closed case changed; mirroring onto a browser the user
        already has open is the feature working normally."""
        self.settings.display_mirror_summon = False
        self.b._minimized = False
        self.b._browsing = True
        self.b.display_item("srv1", "m1")
        self.assertEqual(self.b.route.get("item_id"), "m1")


if __name__ == "__main__":
    unittest.main()


class TestPlaybackInfoPanel(unittest.TestCase):
    """The gear menu's Playback Info panel (#10).

    jellyfin-web reads its own session back off the server to answer this;
    we made the decision ourselves in ``media.Video._get_url_from_source``,
    so the panel is an attribute read. What these pin is that the rows which
    only exist in the transcoding state actually reach the screen — those
    are the ones the panel was added for.
    """

    def _browser(self, **info):
        ctl = HudController()
        if info:
            ctl.playback_info_blob.update(info)
        b = MpvtkBrowser(app=None, source=FakeSource(), controller=ctl)
        b._browsing = False
        b.hud.shown = True
        b.hud.state = {"stopped": False, "is_audio": False, "title": "Movie",
                       "position": 50.0, "duration": 100.0, "paused": False}
        return b, ctl

    @staticmethod
    def _texts(nodes):
        return [n.get("text") or "" for n in nodes]

    def test_the_panel_is_closed_until_it_is_opened(self):
        b, _c = self._browser()
        nodes, _h = build_scene(b, (1280, 720))
        self.assertNotIn("hud-info", ids(nodes))

    def test_the_gear_row_opens_ours_not_mpvs_stats_overlay(self):
        """`i` still opens mpv's stats.lua — a different question (what the
        decoder is doing, not what the server is sending). The gear row is
        this one, so pressing it must not toggle the mpv overlay."""
        b, ctl = self._browser()
        b.hud.menu = "root"
        nodes, handlers = build_scene(b, (1280, 720))
        rows = [n for n in nodes if n.get("id") == "hud-menu"]
        self.assertTrue(rows, "the gear menu did not render")
        items = rows[0].get("items") or []
        self.assertIn("Playback Info", items)
        handlers["hud-menu"]["select"](items.index("Playback Info"),
                                       "Playback Info")
        self.assertTrue(b.hud.info)
        self.assertFalse(any(c[0] == "toggle_stats" for c in ctl.transport),
                         "the gear row toggled mpv's overlay")

    def test_an_open_panel_shows_the_play_method_and_why(self):
        b, _c = self._browser()
        b.hud.info = True
        nodes, _h = build_scene(b, (1280, 720))
        self.assertIn("hud-info", ids(nodes))
        text = " | ".join(self._texts(nodes))
        self.assertIn("Transcoding", text)
        # The reason is the single most useful thing on the panel and the
        # least readable as the server sends it ("VideoCodecNotSupported").
        self.assertIn("The video codec is not supported", text)
        self.assertNotIn("VideoCodecNotSupported", text)

    def test_it_describes_the_streams_of_the_chosen_source(self):
        b, _c = self._browser()
        b.hud.info = True
        nodes, _h = build_scene(b, (1280, 720))
        text = " | ".join(self._texts(nodes))
        for expected in ("HEVC", "3840x2160", "TRUEHD", "7.1", "mkv"):
            self.assertIn(expected, text)

    def test_direct_play_says_which_kind_of_direct(self):
        """The distinction no other client makes, because no other client
        has all three: a local file, a stream of the same bytes, and a
        downloaded copy."""
        for flags, expected in (
                ({"direct_path": True, "offline": False}, "local file"),
                ({"direct_path": False, "offline": False},
                 "stream from server"),
                ({"direct_path": True, "offline": True}, "downloaded copy")):
            b, _c = self._browser(play_method="DirectPlay",
                                  transcode_reasons=[], **flags)
            b.hud.info = True
            nodes, _h = build_scene(b, (1280, 720))
            text = " | ".join(self._texts(nodes))
            self.assertIn("Direct playing", text)
            self.assertIn(expected, text)

    def test_a_direct_play_has_no_reasons_block(self):
        b, _c = self._browser(play_method="DirectPlay", transcode_reasons=[])
        b.hud.info = True
        nodes, _h = build_scene(b, (1280, 720))
        self.assertNotIn("Reasons", self._texts(nodes))

    def test_closing_the_panel_asks_for_a_repaint(self):
        """A Checkbox-shaped trap: nothing reconciles the tree afterwards,
        so a handler that changes state without invalidating leaves the
        panel on screen (see STARTHERE.md on the browser's standing footgun)."""
        b, _c = self._browser()
        b.hud.info = True
        b.invalidated = 0
        real = b.invalidate

        def counting():
            b.invalidated += 1
            real()

        b.invalidate = counting
        _nodes, handlers = build_scene(b, (1280, 720))
        handlers["hud-info-close"]["click"]()
        self.assertFalse(b.hud.info)
        self.assertGreater(b.invalidated, 0)

    def test_the_hud_hiding_takes_the_panel_with_it(self):
        # It is anchored to a bar that is no longer there, and leaving it
        # set brings it back uninvited with the next summon.
        b, _c = self._browser()
        b.hud.info = True
        b.hud.on_hud(False)
        self.assertFalse(b.hud.info)

    def test_nothing_playing_leaves_the_panel_shut(self):
        b, ctl = self._browser()
        ctl.playback_info_blob = None
        ctl.playback_info = lambda: None
        b.hud.info = True
        nodes, _h = build_scene(b, (1280, 720))
        self.assertNotIn("hud-info", ids(nodes))

    def test_the_panel_fits_the_window_it_floats_over(self):
        """The HUD is drawn at every width from a phone-shaped window up.
        A fixed-width panel has its own edges off both sides of a narrow
        one, and the scroll would run past the bottom of a short one."""
        b, _c = self._browser()
        b.hud.info = True
        for size in ((1280, 720), (640, 400), (420, 300)):
            nodes, _h = build_scene(b, size)
            panel = [n for n in nodes if n.get("id") == "hud-info"]
            self.assertTrue(panel, "no panel at %r" % (size,))
            for node in nodes:
                if node.get("id") in ("hud-info", "hud-info-scroll"):
                    self.assertLessEqual(node.get("w") or 0, size[0],
                                         "%s wider than the window at %r"
                                         % (node.get("id"), size))
                    self.assertLessEqual(node.get("h") or 0, size[1],
                                         "%s taller than the window at %r"
                                         % (node.get("id"), size))

    def test_it_shows_what_mpv_is_doing_with_the_stream(self):
        """mpv's own stats.lua overlay is ASS and our HUD is overlay
        bitmaps, which composite above all script ASS — so mpv's numbers
        have always been drawn *behind* the controls you read them from.
        The useful half lives here now, where it is legible."""
        b, _c = self._browser()
        b.hud.info = True
        nodes, _h = build_scene(b, (1280, 720))
        text = " | ".join(self._texts(nodes))
        self.assertIn("gpu-next", text)          # video output
        self.assertIn("Buffered", text)          # why it keeps stalling
        self.assertIn("42.5", text)
        self.assertIn("Dropped frames", text)
        # Both counters, labelled: a decoder drop is a machine that cannot
        # keep up and a VO drop is usually display sync. One combined
        # number sends people to the wrong place.
        self.assertIn("0 output, 3 decoder", text)

    def test_software_decoding_reads_as_no_rather_than_mpvs_word(self):
        b, _c = self._browser()
        b.hud.info = True
        nodes, _h = build_scene(b, (1280, 720))
        rows = " | ".join(self._texts(nodes))
        self.assertIn("Hardware acceleration", rows)
        idx = self._texts(nodes).index("Hardware acceleration")
        self.assertEqual(self._texts(nodes)[idx + 1], "No")

    def test_counters_mpv_has_nothing_to_say_about_are_left_out(self):
        """Not an error state: there is no rendered-fps estimate before the
        first frame and none of the video counters during audio. Zeroes
        would read as measurements."""
        b, ctl = self._browser()
        ctl.player_stats_blob = {"buffered": 1.0}
        b.hud.info = True
        nodes, _h = build_scene(b, (1280, 720))
        text = " | ".join(self._texts(nodes))
        self.assertIn("Buffered", text)
        for absent in ("Video output", "Dropped frames", "A/V sync"):
            self.assertNotIn(absent, text)

    def test_no_player_block_at_all_when_mpv_says_nothing(self):
        b, ctl = self._browser()
        ctl.player_stats_blob = {}
        b.hud.info = True
        nodes, _h = build_scene(b, (1280, 720))
        # The heading must go with its rows; a bare "Player" heading over
        # nothing reads as a panel that failed to load.
        self.assertNotIn("Player", self._texts(nodes))

    def test_a_long_path_is_not_truncated_in_the_panel(self):
        """A wrap=True Text with no explicit `w` measures one line tall, so
        inside a Row it clips and the last visible line is ellipsized —
        which on a path throws away the filename. Same bug, same fix, as
        the Media Info dialog (DialogsMixin.MINFO_VALUE_W)."""
        path = ("/media/Films/Blade_Runner_2049_2017_UHD_Remux/"
                "blade_runner_2049.2017.2160p.remux.mkv")
        b, ctl = self._browser()
        ctl.playback_info_blob["source"] = dict(
            ctl.playback_info_blob["source"], Path=path)
        b.hud.info = True
        nodes, _h = build_scene(b, (1280, 720))
        # Whitespace-stripped: a wrapped Text is several nodes and the
        # breaker drops the space it broke at (docs/readers.md, "a space is
        # not a run"). On screen that is a line break; a rebuild loses it.
        flat = "".join(self._texts(nodes)).replace(" ", "")
        self.assertIn(path, flat)
        self.assertNotIn("…", flat)


def _wait(predicate, timeout=3.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


class AStaleVideoPlaystateTest(unittest.TestCase):
    """A snapshot of a video that has since stopped does not take the window.

    The 1 s ticker's snapshot could land after that video's stop had put the
    library back, and the browser yielded to it: the library came back blank
    after HUD Back, about one in four (S3 e2e, test_input_live). The browser
    asks the player what it holds before the yield and again after.
    """

    VIDEO = {"stopped": False, "is_audio": False, "id": "v1",
             "position": 5.0, "duration": 600.0}

    def _browser(self, answers):
        """``answers``: what the player says it holds, one per question."""
        ctl = FakeController()
        seq = list(answers)
        ctl.playing_item_id = lambda: seq.pop(0) if len(seq) > 1 else seq[0]
        b = MpvtkBrowser(app=None, source=FakeSource(), controller=ctl)
        b._browsing = True          # the stop has already put it back
        return b

    def test_a_snapshot_after_the_stop_is_dropped(self):
        b = self._browser([None])
        for _ in range(3):          # and the ticks after it
            b.on_playstate(dict(self.VIDEO))
            self.assertTrue(b._browsing, "yielded to a video that is gone")
        # Not yielded and then healed: never handed over at all.
        self.assertEqual(0, b.controller.left)

    def test_a_stop_between_the_check_and_the_yield_is_healed(self):
        b = self._browser(["v1", None])
        b.on_playstate(dict(self.VIDEO))
        self.assertTrue(b._browsing, "the stop overtook the yield")
        self.assertIsNone(b.hud.state)

    def test_an_advance_during_the_yield_is_not_a_stop(self):
        """The player moved on to the next item while the window was being
        handed over. That is still playback: re-entering browse put the
        library (and keepaspect off) over the new item until its own
        playstate yielded again."""
        b = self._browser(["v1", "v2"])
        b.on_playstate(dict(self.VIDEO))
        self.assertFalse(b._browsing, "re-entered browse over the next item")

    def test_a_live_video_still_takes_the_window(self):
        b = self._browser(["v1"])
        b.on_playstate(dict(self.VIDEO))
        self.assertFalse(b._browsing)

    SONG = {"stopped": False, "is_audio": True, "id": "a1",
            "position": 0.0, "duration": 200.0}

    def _advancing_to(self, now):
        """The film's snapshot passed the check; by the yield the player had
        moved on to ``now``. The player's refresh re-pushes what it holds."""
        b = self._browser(["v1", now["id"]])
        b.controller.refresh_playstate = lambda: b.on_playstate(dict(now))
        return b

    def test_an_advance_to_a_song_during_the_yield_puts_the_library_back(self):
        """A film skipped half a second in, onto a song: the song's
        playstate puts the library back, and the film's late one must not
        then yield the window to video under it (black background, HUD mode,
        behind music). The yield asks again and lets the player's current
        state have the last word."""
        b = self._advancing_to(self.SONG)
        b.on_playstate(dict(self.VIDEO))
        self.assertTrue(b._browsing, "the film's late yield took the library "
                                     "away from the song")
        self.assertEqual(1, b.controller.entered)

    def test_an_advance_to_another_video_still_keeps_the_window(self):
        b = self._advancing_to(dict(self.VIDEO, id="v2"))
        b.on_playstate(dict(self.VIDEO))
        self.assertFalse(b._browsing, "re-entered browse over the next video")
        self.assertEqual(0, b.controller.entered)
