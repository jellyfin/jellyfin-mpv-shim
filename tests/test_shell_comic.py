"""The comic reader as a screen: pages, placement, and the window it borrows.

Against a **real CBZ** and a real ``ComicArchive``, because everything that
could be wrong here is a question about the archive — which file is page 1,
what shape it is, whether the bytes come out. What is faked is the shell and
the player: the picture is mpv's, so "which page is on screen" has no node
in any scene and the fake controller's record of what it was handed is the
only observable there is.

The placement maths (``gateway/picture.py``) is tested separately and
without a window; here the question is only whether this page feeds it the
right numbers and at the right moments.
"""

# Run as a script, this is what puts the repo root on sys.path -- without
# it `jellyfin_mpv_shim` resolves to whatever is pip-installed. A no-op
# under `discover`; tests/test_module_paths.py is the guard.
if __name__ == "__main__":
    import os
    import sys

    sys.path.insert(0, os.path.dirname(
        os.path.dirname(os.path.abspath(__file__))))

import io
import os
import tempfile
import threading
import unittest
import zipfile

from jellyfin_mpv_shim.mpvtk_browser.app import MpvtkBrowser

from tests._shell_harness import (FakeController, FakeSource, _DeferredPool,
                                  _SyncPool, build_scene, ids)


def build_cbz(path, pages=4, size=(1400, 2100), names=None):
    """A real CBZ of real JPEGs, with the junk a shipped one carries."""
    from PIL import Image

    names = names or ["comic/p%d.jpg" % (i + 1) for i in range(pages)]
    with zipfile.ZipFile(path, "w") as archive:
        for i, name in enumerate(names):
            buffer = io.BytesIO()
            Image.new("RGB", size, (250 - i, 246, 238)).save(
                buffer, "JPEG", quality=60)
            archive.writestr(name, buffer.getvalue())
        archive.writestr("ComicInfo.xml", "<ComicInfo/>")
        archive.writestr("__MACOSX/._p1.jpg", b"resource fork")
    return path


def comic(item_id="cb1", path="/library/A Comic.cbz", **extra):
    return {"Id": item_id, "Name": "A Comic", "Type": "Book", "Path": path,
            **extra}


class ComicHarness(unittest.TestCase):
    def setUp(self):
        # The reading mode is a real, persisted setting: picking Fit Page
        # here would otherwise rewrite the developer's own conf.json and
        # leave every later test opening in whatever this one chose. Same
        # guard, for the same reason, as ReaderHarness.READER_KEYS.
        from jellyfin_mpv_shim.conf import settings

        self._saved_fit = settings.comic_fit
        self._saved_save = settings.save
        settings.save = lambda *a, **k: None
        self.addCleanup(self._restore_settings)
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.cbz = build_cbz(os.path.join(self._tmp.name, "a.cbz"))
        self._track_archives()

    def _track_archives(self):
        """Close every ComicArchive this test opens, however it opened it.

        An archive holds an extraction directory until `close()`, and in the
        app that happens when the comic ROUTE is left -- which a test never
        does. Closing the current route's page is not enough either: a test
        that opens a second comic leaves the first one's directory behind.

        So the constructor is wrapped for the duration, which catches every
        path into it -- the page, and the two tests that build one directly.
        Patched on `pages.comic`, not on `comic`: the page binds the name at
        import (`from ...comic import ComicArchive`), so replacing it on the
        defining module would not be seen.
        """
        from jellyfin_mpv_shim.mpvtk_browser.pages import comic as page_mod

        opened = []
        real = page_mod.ComicArchive

        def tracking(*args, **kwargs):
            archive = real(*args, **kwargs)
            opened.append(archive)
            return archive

        page_mod.ComicArchive = tracking
        self.addCleanup(setattr, page_mod, "ComicArchive", real)

        def close_all():
            for archive in opened:
                try:
                    archive.close()
                except Exception:
                    pass

        self.addCleanup(close_all)

    def _restore_settings(self):
        from jellyfin_mpv_shim.conf import settings

        settings.comic_fit = self._saved_fit
        settings.save = self._saved_save

    def open_comic(self, state=None, **kw):
        source = FakeSource()
        source.libraries = [{"Id": "lib-books", "Name": "Books",
                             "Type": "CollectionFolder",
                             "CollectionType": "books"}]
        item = comic(**kw)
        source.items[item["Id"]] = item
        browser = MpvtkBrowser(app=None, source=source)
        browser._pool = _SyncPool()
        browser.controller = FakeController()
        browser.server = "srv1"
        browser.controller.book_downloads[item["Id"]] = (
            state if state is not None else ("complete", self.cbz))
        browser.navigate({"kind": "comic", "server": "srv1",
                          "item_id": item["Id"], "title": "A Comic"})
        self.item = item
        return browser

    @staticmethod
    def page(browser):
        return browser._page_for(browser.route)


class TestTheVoIsNotPaintedOver(ComicHarness):
    """A comic page is rendered by **mpv's VO**, and the browser's own page
    background is a **bitmap** -- which composites ABOVE the VO. So anything
    that forces a full-window backdrop paints over the comic.

    Two features force one, for unrelated reasons, and neither knew about the
    reader:

    * a theme with `window_gradient` (the Windows Media Centre theme draws
      one, `jf-wmc.json`);
    * "Custom OSC" mode, where `_wants_opaque_backdrop()` paints an opaque
      box to hide the idle screen that OSC draws over the VO background --
      "no colour we give mpv can hide it. Ours is a bitmap, which composites
      above OSD, and is the only thing that can."

    Both have to stand down while a page is on the VO, and the observable is
    the shape of the tree: `build()` returns the bare page when it wants no
    backdrop and wraps it in a `Stack` when it does.
    """

    SIZE = (1280, 720)

    def _backdrop(self, browser):
        """The backdrop widget `build()` put behind the page, or None."""
        from jellyfin_mpv_shim.mpvtk.widgets import Box, Gradient, Stack

        tree = browser.build(self.SIZE)
        if isinstance(tree, Stack) and tree.children:
            first = tree.children[0]
            if isinstance(first, (Gradient, Box)):
                return type(first).__name__
        return None

    def _with_gradient(self):
        """The real Windows Media Centre theme, by name, rather than a
        hand-built gradient: it is the one that reported this, and a theme
        that stopped carrying a gradient should retire this test rather than
        have it keep passing against a fixture."""
        from jellyfin_mpv_shim.mpvtk_browser import theme

        applied = theme.apply("jf-wmc")
        self.addCleanup(theme.apply, "default")
        self.assertTrue(applied.get("window_gradient"),
                        "jf-wmc no longer carries a window gradient")

    def _with_custom_osc(self):
        from unittest import mock

        patcher = mock.patch(
            "jellyfin_mpv_shim.mpv_options.resolve_osc_style",
            return_value="custom")
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_the_backdrop_is_drawn_when_nothing_is_on_the_vo(self):
        """The premise, once per feature. Without it either assertion below
        would pass on a build that never drew a backdrop at all -- which is
        not hypothetical: written with the Custom OSC mock returning "mpv"
        instead of "custom", this file reported a pass for a backdrop that
        was never staged."""
        for label, arm, want in (("gradient theme", self._with_gradient,
                                  "Gradient"),
                                 ("custom osc", self._with_custom_osc, "Box")):
            with self.subTest(feature=label):
                browser = self.open_comic()
                # A route with nothing on the VO -- NOT the comic route with
                # `_showing` popped, which the page sets again on its next
                # build, so the premise would stage the very state it is
                # supposed to be the control for.
                browser.navigate({"kind": "home", "server": "srv1"})
                arm()
                self.assertEqual(
                    self._backdrop(browser), want,
                    "%s drew no backdrop, so its absence over a comic would "
                    "prove nothing" % label)

    def test_a_gradient_theme_stands_down_for_a_comic_page(self):
        browser = self.open_comic()
        browser.route["_showing"] = True
        self._with_gradient()
        self.assertIsNone(
            self._backdrop(browser),
            "the theme's window gradient is painted over the comic: the page "
            "is on mpv's VO and this is a bitmap, which composites above it")

    def test_custom_osc_stands_down_for_a_comic_page(self):
        browser = self.open_comic()
        browser.route["_showing"] = True
        self._with_custom_osc()
        self.assertIsNone(
            self._backdrop(browser),
            "Custom OSC's opaque backdrop is painted over the comic. It is "
            "there to hide the OSC's idle screen, which cannot appear while "
            "the VO is showing a page")


class AnotherFileTookThePagesPlaceTest(ComicHarness):
    """A song keeps the library up, so the reader never yields the window,
    and its page is gone all the same."""

    def test_it_comes_back_when_the_song_stops(self):
        browser = self.open_comic()
        build_scene(browser)
        for n in range(3):
            browser.on_playstate({"id": "s1", "is_audio": True,
                                  "title": "Song", "stopped": False})
            browser.controller.page_up = False
            browser.controller.window_busy = True
            shown = len(browser.controller.pictures)
            browser.enter_browse()          # a mirror summon, say
            build_scene(browser)
            self.assertEqual(shown, len(browser.controller.pictures),
                             "the page came back over the song")
            browser.controller.window_busy = False
            browser.on_playstate({"stopped": True})
            build_scene(browser)
            self.assertEqual(shown + 1, len(browser.controller.pictures),
                             "round %d: the reader stayed blank" % n)

    def test_a_page_still_up_is_not_loaded_again(self):
        """It would jump back to its top."""
        browser = self.open_comic()
        build_scene(browser)
        shown = len(browser.controller.pictures)
        for _ in range(3):
            browser.on_playstate({"stopped": True})
            build_scene(browser)
        self.assertEqual(shown, len(browser.controller.pictures))

    def test_not_over_a_film_that_is_opening(self):
        """Nothing is playing yet as far as the browser knows, and the page
        loaded now would be loaded over the film."""
        browser = self.open_comic()
        build_scene(browser)
        for n in range(3):
            browser.controller.page_up = False
            browser.controller.window_busy = True
            shown = len(browser.controller.pictures)
            browser.enter_browse()
            build_scene(browser)
            self.assertEqual(shown, len(browser.controller.pictures))
            # Cancelled: the player says the window is free.
            browser.controller.window_busy = False
            browser.on_playstate({"stopped": True})
            build_scene(browser)
            self.assertEqual(shown + 1, len(browser.controller.pictures),
                             "round %d: the reader stayed blank" % n)

    def test_only_the_reader_asks_for_a_page(self):
        browser = self.open_comic()
        build_scene(browser)
        asked = browser.controller.wanted_a_page
        browser.enter_browse()
        self.assertIs(True, asked[-1])
        browser.go_back()
        for _ in range(3):
            browser.on_playstate({"stopped": True})
            self.assertIs(False, asked[-1])


class TestOpening(ComicHarness):
    def test_a_downloaded_comic_opens_on_its_first_page(self):
        browser = self.open_comic()
        page = self.page(browser)
        self.assertEqual(page.page_count(), 4)
        self.assertEqual(page.page_index(), 0)
        self.assertTrue(browser.controller.pictures,
                        "no page was handed to the player")

    def test_the_page_handed_over_is_a_real_file(self):
        browser = self.open_comic()
        build_scene(browser)
        path = browser.controller.pictures[-1]
        self.assertTrue(os.path.exists(path))
        self.assertGreater(os.path.getsize(path), 0)

    def test_a_comic_that_is_not_downloaded_yet_is_fetched(self):
        browser = self.open_comic(state=(None, None))
        build_scene(browser)
        self.assertTrue(browser.controller.enqueued
                        or browser.controller.opened,
                        "nothing was fetched")

    def test_a_file_that_is_not_a_comic_says_so(self):
        bad = os.path.join(self._tmp.name, "broken.cbz")
        with open(bad, "wb") as handle:
            handle.write(b"not a zip")
        browser = self.open_comic(state=("complete", bad))
        build_scene(browser)
        self.assertTrue(browser.route.get("_error"),
                        "a broken comic opened without complaint")


class TestPaging(ComicHarness):
    def test_turning_pages_hands_over_each_one_in_order(self):
        """Over the whole comic, and against the ARCHIVE's order.

        The extracted filename is built from the index, so asserting
        ``page00000.jpg, page00001.jpg…`` says only that the index counted
        up — it holds whatever order the archive was read in. The reading
        order *is* the natural sort, so the fixture is named to make a
        lexicographic sort visibly wrong (1, 10, 11, 2 instead of
        1, 2, 10, 11) and the assertion follows the bytes.
        """
        names = ["c/p1.jpg", "c/p2.jpg", "c/p10.jpg", "c/p11.jpg"]
        self.cbz = build_cbz(os.path.join(self._tmp.name, "order.cbz"),
                             names=names)
        browser = self.open_comic()
        build_scene(browser)
        page = self.page(browser)
        self.assertEqual(page.archive.pages, names,
                         "the archive is not in reading order")
        seen = [self._page_bytes(browser)]
        for _i in range(3):
            page._turn(1)
            seen.append(self._page_bytes(browser))
        self.assertEqual(page.page_index(), 3)
        expected = [self._entry_bytes(name) for name in names]
        self.assertEqual(seen, expected,
                         "the pages were handed over in the wrong order")

    def _page_bytes(self, browser):
        with open(browser.controller.pictures[-1], "rb") as handle:
            return handle.read()

    def _entry_bytes(self, name):
        with zipfile.ZipFile(self.cbz) as archive:
            return archive.read(name)

    def test_paging_stops_at_both_ends(self):
        browser = self.open_comic()
        build_scene(browser)
        page = self.page(browser)
        page._turn(-1)
        self.assertEqual(page.page_index(), 0)
        for _i in range(10):
            page._turn(1)
        self.assertEqual(page.page_index(), 3)

    def test_a_page_entered_backwards_starts_at_its_bottom(self):
        """Paging back and landing at the top means scrolling down to see
        what you went back for, on every page you walk back through."""
        # Fit-width explicitly: this test is about how a page TALLER
        # than the window behaves, and it used to get that from the
        # `comic_fit` default. The default is now "page", and a test
        # that reads a default is a test of the default.
        from jellyfin_mpv_shim.conf import settings

        settings.comic_fit = "width"
        browser = self.open_comic()
        build_scene(browser)
        page = self.page(browser)
        page._turn(1)
        forward = browser.controller.picture_views[-1]["pan_y"]
        page._turn(-1)
        backward = browser.controller.picture_views[-1]["pan_y"]
        # Less, not greater: video-pan-y moves the PICTURE, so the top of a
        # page is the larger value. Asserting it the other way round is how
        # the sign error this caught survived being written twice.
        self.assertLess(backward, forward,
                        "going back landed at the top of the page")

    def test_the_jump_box_goes_to_that_page(self):
        browser = self.open_comic()
        _nodes, handlers = build_scene(browser)
        handlers["cm-page"]["submit"]("3")
        self.assertEqual(self.page(browser).page_index(), 2)

    def test_a_jump_outside_the_comic_is_clamped_not_obeyed(self):
        browser = self.open_comic()
        _nodes, handlers = build_scene(browser)
        handlers["cm-page"]["submit"]("99")
        self.assertEqual(self.page(browser).page_index(), 3)
        handlers["cm-page"]["submit"]("nonsense")
        self.assertEqual(self.page(browser).page_index(), 3)

    def test_a_turn_key_turns_the_page(self):
        browser = self.open_comic()
        build_scene(browser)
        browser._on_claimed_key = browser._on_claimed_key
        page = self.page(browser)
        page.on_key("RIGHT")
        self.assertEqual(page.page_index(), 1)
        page.on_key("LEFT")
        self.assertEqual(page.page_index(), 0)
        page.on_key("END")
        self.assertEqual(page.page_index(), 3)
        page.on_key("HOME")
        self.assertEqual(page.page_index(), 0)


class TestPlacement(ComicHarness):
    def test_the_default_opens_a_whole_page(self):
        """The shipped default is Fit Page.

        It was Fit Width, and on most window sizes that opens a comic zoomed
        into the top of the page with the rest below the fold, which is not
        what opening a book should look like [iw]. Pinned because it is a
        decision: the four tests below that need fit-width now say so, and
        this is the one that says what a reader who has chosen nothing gets.
        """
        from jellyfin_mpv_shim.conf import settings

        self.assertEqual(settings.comic_fit, "page",
                         "the shipped default changed without this test "
                         "being part of the decision")
        browser = self.open_comic()
        build_scene(browser)
        self.assertEqual(self.page(browser).mode(), "page")

    def test_the_first_page_is_fitted_to_the_width(self):
        from jellyfin_mpv_shim.conf import settings

        settings.comic_fit = "width"      # the mode this test is about
        browser = self.open_comic()
        build_scene(browser)
        view = browser.controller.picture_views[-1]
        self.assertIsNotNone(view["zoom"])
        # A 1400x2100 page in a 1280x720 window: fitting the width is a
        # long way past fitting the window, so the zoom is positive.
        self.assertGreater(view["zoom"], 0.0)

    def test_fit_page_is_smaller_than_fit_width(self):
        # Fit-width explicitly: this test is about how a page TALLER
        # than the window behaves, and it used to get that from the
        # `comic_fit` default. The default is now "page", and a test
        # that reads a default is a test of the default.
        from jellyfin_mpv_shim.conf import settings

        settings.comic_fit = "width"
        browser = self.open_comic()
        build_scene(browser)
        page = self.page(browser)
        wide = browser.controller.picture_views[-1]["zoom"]
        page._set_mode("page")
        whole = browser.controller.picture_views[-1]["zoom"]
        self.assertLess(whole, wide)

    def test_the_reading_mode_is_sticky(self):
        """A preference about how somebody reads comics, not about one
        comic — so the next one opens the way the last was being read."""
        from jellyfin_mpv_shim.conf import settings

        browser = self.open_comic()
        build_scene(browser)
        self.page(browser)._set_mode("page")
        self.assertEqual(settings.comic_fit, "page")

        again = self.open_comic()
        build_scene(again)
        page = self.page(again)
        self.assertEqual(page.mode(), "page")
        self.assertEqual(browser.controller.picture_views[-1]["zoom"],
                         again.controller.picture_views[-1]["zoom"])

    def test_a_hand_edited_mode_falls_back_rather_than_reaching_mpv(self):
        """The setting is a plain string in a JSON file somebody can type
        into, and an unknown one would go straight to fit_zoom."""
        from jellyfin_mpv_shim.conf import settings

        settings.comic_fit = "enormous"
        browser = self.open_comic()
        build_scene(browser)
        self.assertEqual(self.page(browser).mode(), "width")

    def test_zooming_walks_the_steps_and_stops(self):
        browser = self.open_comic()
        build_scene(browser)
        page = self.page(browser)
        seen = []
        for _i in range(12):
            page._step_zoom(1)
            seen.append(page.zoom())
        self.assertEqual(seen, sorted(seen), "the zoom did not keep rising")
        self.assertEqual(seen[-1], seen[-2], "the zoom did not stop")
        for _i in range(12):
            page._step_zoom(-1)
        self.assertEqual(page.zoom(), 0.5)

    def test_a_zoom_change_reaches_the_player(self):
        browser = self.open_comic()
        build_scene(browser)
        page = self.page(browser)
        before = browser.controller.picture_views[-1]["zoom"]
        page._step_zoom(1)
        self.assertGreater(browser.controller.picture_views[-1]["zoom"],
                           before)

    def test_resizing_the_window_replaces_the_page(self):
        """The window is what the zoom is measured against, so a resize
        moves it — and the page is only redrawn when something asks."""
        # Fit-width explicitly: this test is about how a page TALLER
        # than the window behaves, and it used to get that from the
        # `comic_fit` default. The default is now "page", and a test
        # that reads a default is a test of the default.
        from jellyfin_mpv_shim.conf import settings

        settings.comic_fit = "width"
        browser = self.open_comic()
        build_scene(browser, size=(1280, 720))
        before = browser.controller.picture_views[-1]["zoom"]
        build_scene(browser, size=(1920, 720))
        self.assertNotEqual(browser.controller.picture_views[-1]["zoom"],
                            before)


class TestGestures(ComicHarness):
    """The wheel and the drag live in the renderer; these are the two
    answers it cannot give itself."""

    class PanApp:
        """Records what gesture model the renderer was handed."""

        def __init__(self):
            self.models = []

        def set_picture_pan(self, config=None):
            self.models.append(config)

        def node_rect(self, _node_id):
            return None

        def scroll_offsets(self):
            return {}

        def invalidate(self):
            pass

        def claim_keys(self, keys=()):
            pass

    def open_comic(self, *a, **kw):
        browser = super().open_comic(*a, **kw)
        browser.app = self.PanApp()
        build_scene(browser)
        return browser

    def models(self, browser):
        return [m for m in browser.app.models if m]

    def test_the_renderer_is_given_a_clamp_and_a_unit(self):
        browser = self.open_comic()
        self.page(browser)._place()
        model = self.models(browser)[-1]
        for key in ("unitx", "unity", "minx", "maxx", "miny", "maxy",
                    "step"):
            self.assertIn(key, model)
        self.assertGreater(model["unity"], model["unitx"],
                           "a portrait page came out wider than it is tall")
        self.assertLessEqual(model["miny"], model["maxy"])

    def test_the_unit_is_the_displayed_size_not_the_window(self):
        """mpv's pan is measured in the scaled picture (measured — see
        tests/test_picture_view.py). Handing over the window's size instead
        makes every drag wrong by whatever the zoom is."""
        # Fit-width explicitly: this test is about how a page TALLER
        # than the window behaves, and it used to get that from the
        # `comic_fit` default. The default is now "page", and a test
        # that reads a default is a test of the default.
        from jellyfin_mpv_shim.conf import settings

        settings.comic_fit = "width"
        browser = self.open_comic()
        page = self.page(browser)
        page._place()
        model = self.models(browser)[-1]
        window = browser.route["_window"]
        self.assertAlmostEqual(model["unitx"], window[0], delta=2,
                               msg="fit-width should display at window "
                                   "width")
        self.assertGreater(model["unity"], window[1],
                           "a fit-width page is taller than the window")

    def test_zooming_re_sends_the_model(self):
        """The clamp is a function of the zoom, so a stale one lets the
        page be dragged off the screen."""
        browser = self.open_comic()
        page = self.page(browser)
        page._place()
        before = self.models(browser)[-1]
        page._step_zoom(1)
        after = self.models(browser)[-1]
        self.assertNotEqual(before["unity"], after["unity"])

    def test_a_wheel_notch_off_the_bottom_turns_the_page(self):
        browser = self.open_comic()
        page = self.page(browser)
        page.on_picture_gesture("vpan", {"edge": "bottom"})
        self.assertEqual(page.page_index(), 1)
        page.on_picture_gesture("vpan", {"edge": "top"})
        self.assertEqual(page.page_index(), 0)

    def test_fit_page_still_sends_a_model_on_every_turn(self):
        """`MpvtkApp.set_picture_pan` skips an unchanged model, and the
        renderer releases its end-of-page interlock when a fresh one
        arrives. In Fit Page every page is fitted whole, so consecutive
        pages of the same size produce a byte-identical clamp — no message,
        no release, and the wheel turned exactly one page and then went
        dead. Fit Width hid it: a taller page has a pan range, so its clamp
        really does change."""
        browser = self.open_comic()
        page = self.page(browser)
        page._set_mode("page")
        first = self.models(browser)[-1]
        page.on_picture_gesture("vpan", {"edge": "bottom"})
        second = self.models(browser)[-1]
        self.assertNotEqual(first, second,
                            "the renderer was handed the same clamp twice, "
                            "so it never released the interlock")

    def test_an_unchanged_model_is_not_re_sent(self):
        """The other half of the pair, on the real app: the skip is what
        keeps a repaint from costing a message, and it is why the payload
        above has to differ on its own."""
        from jellyfin_mpv_shim.mpvtk.app import MpvtkApp

        sent = []

        class Backend:
            def command(self, *args):
                sent.append(args)

        app = MpvtkApp.__new__(MpvtkApp)
        app.backend = Backend()
        app._picture_pan = None
        app._pan_lock = threading.Lock()
        model = {"unitx": 1.0, "unity": 2.0, "minx": 0.0, "maxx": 0.0,
                 "miny": 0.0, "maxy": 0.0, "step": 120, "page": 0}
        app.set_picture_pan(model)
        app.set_picture_pan(dict(model))
        self.assertEqual(len(sent), 1)
        app.set_picture_pan(dict(model, page=1))
        self.assertEqual(len(sent), 2)

    def test_ctrl_wheel_zooms(self):
        browser = self.open_comic()
        page = self.page(browser)
        before = page.zoom()
        page.on_picture_gesture("vzoom", {"dir": 1})
        self.assertGreater(page.zoom(), before)
        page.on_picture_gesture("vzoom", {"dir": -1})
        self.assertEqual(page.zoom(), before)

    def test_leaving_drops_the_model(self):
        """A gesture model that outlives its page pans a picture nobody
        can see."""
        browser = self.open_comic()
        browser.go_back()
        build_scene(browser)
        self.assertIsNone(browser.app.models[-1])


class TestYieldingTheWindow(ComicHarness):
    """What a page took hold of has to be given back when the browser hands
    the window to playback.

    ``build()`` returns before ``_retire_page`` once ``_browsing`` is
    False, so a page that yields is never retired — which is why none of
    this is covered by the leaving-the-route tests. Every one of these
    outlives the page in a way the user feels.
    """

    class GrabApp:
        def __init__(self):
            self.claims = []
            self.models = []

        def claim_keys(self, keys=()):
            self.claims.append(tuple(keys))

        def set_picture_pan(self, config=None):
            self.models.append(config)

        def node_rect(self, _node_id):
            return None

        def scroll_offsets(self):
            return {}

        def invalidate(self):
            pass

    def open_comic(self, *a, **kw):
        browser = super().open_comic(*a, **kw)
        browser.app = self.GrabApp()
        build_scene(browser)
        return browser

    def test_yielding_to_playback_resets_the_pictures_zoom(self):
        """video-zoom and video-pan are GLOBAL mpv options, so a film that
        started while a comic was open inherits the page's zoom — and so
        does every film after it, because clear_picture refuses once
        _video is set."""
        browser = self.open_comic()
        self.page(browser)._place()
        self.assertEqual(browser.controller.picture_views_reset, 0)
        browser._yield()
        self.assertGreaterEqual(browser.controller.picture_views_reset, 1)

    def test_yielding_to_playback_gives_the_keys_back(self):
        """SPACE stays force-bound to the reader otherwise: pause is dead
        and instead turns the page and reports the new position."""
        browser = self.open_comic()
        browser._yield()
        self.assertEqual(browser.app.claims[-1], ())

    def test_yielding_to_playback_drops_the_pan_model(self):
        """Or a wheel notch pans the playing video inside the comic's
        clamp."""
        browser = self.open_comic()
        self.page(browser)._place()
        browser._yield()
        self.assertIsNone(browser.app.models[-1])

    def test_minimizing_releases_the_same_three_things(self):
        browser = self.open_comic()
        self.page(browser)._place()
        browser.minimize()
        self.assertEqual(browser.app.claims[-1], ())
        self.assertIsNone(browser.app.models[-1])
        self.assertGreaterEqual(browser.controller.picture_views_reset, 1)


class TestAbandonedOpen(ComicHarness):
    """A book whose open is still in flight when the user navigates away.

    **On `_DeferredPool`, deliberately.** Every other suite here installs
    `_SyncPool`, which runs work at submit time — so the window this is
    about, a job in flight across a navigation, cannot exist in them, and
    the bug below shipped under a green suite for exactly that reason.
    """

    def open_deferred(self):
        source = FakeSource()
        source.libraries = [{"Id": "lib-books", "Name": "Books",
                             "Type": "CollectionFolder",
                             "CollectionType": "books"}]
        item = comic()
        source.items[item["Id"]] = item
        browser = MpvtkBrowser(app=None, source=source)
        pool = _DeferredPool()
        browser._pool = pool
        browser.controller = FakeController()
        browser.server = "srv1"
        browser.controller.book_downloads[item["Id"]] = ("complete", self.cbz)
        browser.navigate({"kind": "comic", "server": "srv1",
                          "item_id": item["Id"], "title": "A Comic"})
        return browser, pool

    def test_navigating_away_mid_open_does_not_strand_the_route(self):
        """AsyncRunner drops BOTH callbacks when the epoch has moved on, so
        a flag cleared only in done/failed is never cleared at all — and
        every re-entry is gated on it. That history entry then says
        "Getting the comic…" for the rest of the session.
        """
        browser, pool = self.open_deferred()
        route = browser.route
        pool.release(0)                    # the item load lands...
        self.assertTrue(route.get("_opening"),
                        "the archive open is not in flight")   # ...and submits
        browser.go_back()                  # bumps the epoch
        pool.release(0)                    # the open finishes, too late
        self.assertFalse(route.get("_opening"),
                         "the in-flight flag was never cleared, so this "
                         "route can never open the file again")

    def test_coming_back_to_an_abandoned_open_still_opens_the_comic(self):
        """The whole point of clearing the flag: the route is re-enterable.
        The route dict survives in the history with its data intact, so
        load() will not run again and only the render path can notice."""
        browser, pool = self.open_deferred()
        pool.release(0)
        browser.go_back()
        pool.release(0)                    # abandoned
        browser.go_forward()
        build_scene(browser)               # the render path re-opens
        pool.drain()
        build_scene(browser)
        pool.drain()
        self.assertIsNone(browser.route.get("_error"))
        self.assertIsNotNone(self.page(browser).archive,
                             "the comic never re-opened")


class TestOutOfOrderAndFailure(ComicHarness):
    """Extractions run on a pool several jobs deep when a turn key is held,
    and they finish in whatever order they finish."""

    def deferred(self):
        source = FakeSource()
        source.libraries = [{"Id": "lib-books", "Name": "Books",
                             "Type": "CollectionFolder",
                             "CollectionType": "books"}]
        item = comic()
        source.items[item["Id"]] = item
        browser = MpvtkBrowser(app=None, source=source)
        pool = _DeferredPool()
        browser._pool = pool
        browser.controller = FakeController()
        browser.server = "srv1"
        browser.controller.book_downloads[item["Id"]] = ("complete", self.cbz)
        browser.navigate({"kind": "comic", "server": "srv1",
                          "item_id": item["Id"], "title": "A Comic"})
        pool.release(0)          # item load
        pool.release(0)          # archive open (submits page 0)
        return browser, pool

    def test_a_late_page_does_not_overwrite_a_newer_one(self):
        """Two turns in flight, the FIRST answering last. Without the
        index check the window shows page 1 while the bar reads "3 of 4",
        and it stays wrong until the next turn."""
        browser, pool = self.deferred()
        pool.release(0)                      # page 0 lands
        page = self.page(browser)
        page._turn(1)
        page._turn(1)                        # two extractions queued
        self.assertEqual(page.page_index(), 2)
        pool.release_last()                  # page 2 answers first
        handed = browser.controller.pictures[-1]
        pool.release(0)                      # page 1 answers late
        self.assertEqual(browser.controller.pictures[-1], handed,
                         "a stale extraction replaced the current page")

    def test_a_failure_on_a_route_left_behind_is_dropped(self):
        """Leaving mid-extraction used to write our own cleanup's errno
        onto the route — and `_error` is read before anything else on the
        way back in, so that history entry was a dead end."""
        browser, pool = self.deferred()
        route = browser.route
        browser.go_back()
        route["_comic"] = None               # what close() does
        pool.drain()
        self.assertIsNone(route.get("_error"))

    def test_a_failed_page_keeps_the_bars_and_clears_on_the_next_good_one(
            self):
        """"comic" is CHROME_FREE, so an error that replaces the whole
        screen leaves no Back button and no way out but the tray."""
        browser = self.open_comic()
        build_scene(browser)
        page = self.page(browser)
        browser.route["_error"] = "page 2 is corrupt"
        nodes, _handlers = build_scene(browser)
        found = ids(nodes)
        self.assertIn("cm-back", found, "the error left no way out")
        self.assertIn("cm-next", found)
        page._turn(1)
        self.assertIsNone(browser.route.get("_error"),
                          "a good page did not clear the error")

    def test_the_page_is_put_back_after_the_window_is_handed_over(self):
        """Yielding issues `stop`; the route is never retired, so nothing
        else notices the window is empty."""
        browser = self.open_comic()
        build_scene(browser)
        before = len(browser.controller.pictures)
        browser._yield()
        browser._browsing = True             # the window comes back
        build_scene(browser)
        self.assertGreater(len(browser.controller.pictures), before,
                           "the comic never went back in the window")


class TestArchiveLifetime(ComicHarness):
    def test_closing_is_final_and_a_late_worker_gives_up(self):
        """close() deletes files a worker may be mid-write on. Re-creating
        the directory on demand afterwards would leak one per race."""
        from jellyfin_mpv_shim.comic import ComicArchive, ComicError

        archive = ComicArchive(self.cbz)
        first = archive.page_path(0)
        self.assertTrue(os.path.exists(first))
        archive.close()
        self.assertFalse(os.path.exists(first))
        self.assertIsNone(archive.dir())
        with self.assertRaises(ComicError):
            archive.page_path(1)

    def test_the_cache_is_wider_than_the_pool(self):
        """Extractions run on that pool, so a narrower cache has one
        worker trimming a file another has just handed to mpv."""
        from jellyfin_mpv_shim import comic as comic_mod

        self.assertGreater(comic_mod.PAGE_CACHE, 4)

    def test_concurrent_extraction_of_every_page_is_consistent(self):
        """Threads rather than a pool double, because the bookkeeping this
        guards is real locking and a fake would not exercise it."""
        import threading

        from jellyfin_mpv_shim.comic import ComicArchive

        big = build_cbz(os.path.join(self._tmp.name, "many.cbz"), pages=12,
                        size=(80, 120))
        archive = ComicArchive(big)
        self.addCleanup(archive.close)
        seen, errors = {}, []

        def grab(i):
            try:
                path = archive.page_path(i)
                with open(path, "rb") as handle:
                    seen[i] = handle.read()
            except Exception as exc:      # noqa: BLE001 - reported below
                errors.append(exc)

        threads = [threading.Thread(target=grab, args=(i,)) for i in range(12)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        with zipfile.ZipFile(big) as source:
            for i, name in enumerate(archive.pages):
                self.assertEqual(seen[i], source.read(name),
                                 "page %d came back as another page" % i)


class TestShutdown(ComicHarness):
    def test_quitting_inside_a_comic_deletes_the_extracted_pages(self):
        """The live page is never retired — retirement is observed from
        build(), which stops running — so nothing else drops what it
        holds."""
        browser = self.open_comic()
        build_scene(browser)
        path = browser.controller.pictures[-1]
        self.assertTrue(os.path.exists(path))
        browser.shutdown(free_bitmaps=False)
        self.assertFalse(os.path.exists(path),
                         "the extracted pages outlived the app")


class TestResume(ComicHarness):
    def test_a_comic_opens_where_the_server_says_it_was_left(self):
        browser = self.open_comic(
            RunTimeTicks=4 * 10000,
            UserData={"PlaybackPositionTicks": 2 * 10000})
        self.assertEqual(self.page(browser).page_index(), 2)

    def test_turning_a_page_reports_it_back(self):
        browser = self.open_comic()
        build_scene(browser)
        page = self.page(browser)
        page._turn(1)
        self.assertTrue(browser.controller.positions_written,
                        "nothing was reported to the server")
        item_id, ticks = browser.controller.positions_written[-1]
        self.assertEqual(item_id, "cb1")
        self.assertEqual(ticks, 1 * 10000)

    def test_the_reported_page_tracks_the_reading(self):
        """Over the whole comic, because the failure this catches is an
        index that drifts by one somewhere in the middle rather than at
        either end."""
        browser = self.open_comic()
        build_scene(browser)
        page = self.page(browser)
        for expected in range(1, 4):
            page._turn(1)
            _id, ticks = browser.controller.positions_written[-1]
            self.assertEqual(ticks, expected * 10000)

    def test_a_stored_page_past_the_end_is_clamped(self):
        """The count the server probed is its own count of the entries,
        and a file added or removed since would resume past the end."""
        browser = self.open_comic(
            RunTimeTicks=99 * 10000,
            UserData={"PlaybackPositionTicks": 90 * 10000})
        self.assertEqual(self.page(browser).page_index(), 3)


class TestLeaving(ComicHarness):
    def test_leaving_takes_the_picture_down(self):
        """It is mpv's picture, so nothing else will: the comic would
        otherwise sit behind the library grid."""
        browser = self.open_comic()
        build_scene(browser)
        self.assertEqual(browser.controller.pictures_cleared, 0)
        browser.go_back()
        build_scene(browser)
        self.assertGreaterEqual(browser.controller.pictures_cleared, 1)

    def test_leaving_deletes_the_pages_it_extracted(self):
        browser = self.open_comic()
        build_scene(browser)
        path = browser.controller.pictures[-1]
        self.assertTrue(os.path.exists(path))
        browser.go_back()
        build_scene(browser)
        self.assertFalse(os.path.exists(path),
                         "the extracted page was left on disk")

    def test_going_back_in_reopens_the_comic(self):
        """close() has to leave the page usable, not spent: the route dict
        survives in the history with its data intact, so load() will not
        run again and only the render pass can notice the archive is
        gone."""
        browser = self.open_comic()
        build_scene(browser)
        browser.go_back()
        build_scene(browser)
        browser.go_forward()
        build_scene(browser)
        page = self.page(browser)
        self.assertIsNotNone(page.archive, "the comic did not re-open")
        self.assertTrue(os.path.exists(browser.controller.pictures[-1]))


class TestChrome(ComicHarness):
    def test_the_bar_offers_paging_zoom_and_a_mode(self):
        browser = self.open_comic()
        nodes, _handlers = build_scene(browser)
        found = ids(nodes)
        for node_id in ("cm-prev", "cm-next", "cm-page", "cm-zoom-in",
                        "cm-zoom-out", "cm-mode", "cm-back"):
            self.assertIn(node_id, found)

    def test_the_reader_draws_no_page_of_its_own(self):
        """The picture is mpv's. A bitmap here would be drawn *over* it —
        overlay images composite above everything the renderer draws — so
        one appearing means the page has quietly gone back to rasterizing
        comics in Python."""
        browser = self.open_comic()
        nodes, _handlers = build_scene(browser)
        self.assertFalse([n for n in nodes if n["t"] in ("img", "imgmap")],
                         "the comic page drew a bitmap")


if __name__ == "__main__":
    unittest.main()


class FailedPageDoesNotRetryForeverTest(ComicHarness):
    """The comic reader's re-show guard is wrong on both arms.

    The `elif archive is not None and not _showing` arm -- the one that
    re-shows a page after the browser yielded to playback and came back --
    has no `_error` guard and no in-flight marker. `_show_page`'s `failed`
    sets `_error` and invalidates; `done` is what sets `_showing`. So on a
    failure `_showing` stays False, the next render re-enters the same arm,
    and it dispatches again: one pool job and one full scene build per
    iteration, at render-loop rate, on the shared api pool.

    And `close()` pops `_showing` and `_comic` but keeps `_error` -- while the
    OTHER arm, the re-open, is `_error`-guarded. So leaving a comic on a bad
    page and coming back finds the archive gone and the re-open refused: the
    in-place recovery (`done` clears `_error` on the first page that reads)
    becomes unreachable the moment the user does the natural thing and leaves.
    """

    def test_a_failing_page_is_not_re_extracted_every_repaint(self):
        browser = self.open_comic()
        build_scene(browser)
        page = self.page(browser)
        calls = []

        def boom(index):
            calls.append(index)
            raise OSError("No space left on device")

        browser.route["_comic"].page_path = boom
        browser.route.pop("_showing", None)      # as a yield leaves it
        browser.route["_error"] = "page 2 is corrupt"

        for _ in range(5):
            build_scene(browser)

        self.assertLessEqual(
            len(calls), 1,
            "the failing page was re-extracted on every repaint: %d "
            "extractions across five renders" % len(calls))

    def test_leaving_and_returning_can_recover(self):
        """`close()` gives up the archive, so the error it left describes a
        page of a comic we are no longer holding."""
        browser = self.open_comic()
        build_scene(browser)
        route = browser.route
        route["_error"] = "page 2 is corrupt"

        self.page(browser).close()
        self.assertIsNone(route.get("_error"),
                          "the error outlived the archive it described, so "
                          "the re-open on the way back in is refused and the "
                          "comic is dead for the session")
