"""Drag to scroll (#870) through mpv's real input layer.

`tests/lua/test_renderer.lua` ("drag to scroll") covers every surface
against a faked mpv. This is the half it cannot reach: mpv's own section
stack deciding that the held button and the moves reach the renderer at all,
and the browser on a real library answering the gesture. The press, moves
and release are mpv's `mouse` and `keydown`/`keyup` commands, which enter
`input/input.c` where a VO's pointer does (see test_mouse_routing's
docstring). No real touch device: mpv's touch emulation feeds this same
path, MBTN_LEFT plus mouse moves.
"""

import os
import sys
import time
import threading
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _e2e  # noqa: E402

from test_mpvtk_browser import _spawn_handle  # noqa: E402


@_e2e.require_server_and_mpv
class DragToScrollTest(unittest.TestCase):
    """On the setting's own default, which is what a fresh profile gets."""

    def setUp(self):
        from jellyfin_mpv_shim import conf
        from jellyfin_mpv_shim.mpvtk.app import MpvtkApp
        from jellyfin_mpv_shim.mpvtk.rawimage import MemoryStore, cache_dir
        from jellyfin_mpv_shim.mpvtk_browser.app import MpvtkBrowser
        from jellyfin_mpv_shim.mpvtk_browser.strips import StripStore

        saved = conf.settings.touch_scroll
        self.addCleanup(setattr, conf.settings, "touch_scroll", saved)
        conf.settings.touch_scroll = conf.Settings().touch_scroll
        # Nothing here may write the developer's config.
        patcher = __import__("unittest.mock").mock.patch.object(
            conf.settings, "save")
        patcher.start()
        self.addCleanup(patcher.stop)

        self.session = _e2e.Session()
        _e2e.normalise_home_layout(self.session)
        self.addCleanup(self.session.stop)
        self.source = self.session.library_source()
        self.addCleanup(self.source.stop)

        self.handle, ext = _spawn_handle()
        self.app = MpvtkApp.attach(self.handle, ext=ext)
        strips = (StripStore(mem_store=MemoryStore()) if self.app.in_process
                  else StripStore(cache_dir=cache_dir("mpvtk-touch-")))
        self.browser = MpvtkBrowser(self.app, self.source,
                                    server_uuid=_e2e.SOURCE_UUID, strips=strips)
        self._thread = threading.Thread(
            target=lambda: self.app.run(self.browser.build), daemon=True)
        self._thread.start()
        self.addCleanup(self._teardown)
        self.assertTrue(self.app.ready.wait(20), "renderer never came up")
        self._wait(lambda: (self._state().get("overlays") or 0) >= 1,
                   "the browser never rendered a strip")

    def _teardown(self):
        try:
            self.app.quit()
            self._thread.join(timeout=5)
        finally:
            try:
                self.browser.shutdown(free_bitmaps=False)
            except Exception:
                pass
            try:
                self.handle.terminate()
            except Exception:
                pass

    def _state(self):
        return self.app.debug_state() or {}

    def _wait(self, pred, why, timeout=10.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            if pred():
                return True
            time.sleep(0.15)
        self.fail(why)

    def _page_offset(self):
        sc = self._state().get("scroll") or {}
        return max(sc.values()) if sc else 0

    def _a_tile(self):
        """An on-screen home tile's upper quarter, in window pixels."""
        state = self._state()
        ww, wh = state.get("w") or 0, state.get("h") or 0
        for n in (self.app._nodes or []):
            if not str(n.get("id") or "").startswith("row-"):
                continue
            if not (n.get("click") and n.get("ctx") and n.get("w")):
                continue
            cx = int(n["x"] + n["w"] / 2)
            cy = int(n["y"] + n["h"] * 0.25 - self._page_offset())
            if 0 <= cx < ww and wh / 2 <= cy < wh - 40:
                return n["id"], cx, cy
        self.fail("no home tile in the lower half of the window to drag")

    def _swipe_up(self, x, y, distance=240, steps=8):
        """Press, drag up ``distance`` px in ``steps`` moves, release."""
        self.handle.command("mouse", x + 4, y + 4)
        time.sleep(0.15)
        self.handle.command("mouse", x, y)
        time.sleep(0.2)
        self.handle.command("keydown", "MBTN_LEFT")
        time.sleep(0.1)
        for i in range(1, steps + 1):
            self.handle.command("mouse", x, int(y - distance * i / steps))
            time.sleep(0.05)
        self.handle.command("keyup", "MBTN_LEFT")
        time.sleep(0.5)

    def _route(self):
        """Where you are: each page's kind and the item it is about. Not the
        whole entry -- Home's entry also caches its rows, which keep
        arriving after the first frame, and that is not a click."""
        return [(e.get("kind"), e.get("item_id") or e.get("parent_id")
                 or e.get("id")) for e in (self.browser.nav_stack or [])]

    def test_a_swipe_on_a_tile_scrolls_the_home_page(self):
        _tile, x, y = self._a_tile()
        before, route = self._page_offset(), self._route()
        self._swipe_up(x, y)
        self._wait(lambda: self._page_offset() >= before + 150,
                   "a 240px swipe moved the page from %s to %s"
                   % (before, self._page_offset()))
        self.assertEqual(route, self._route(),
                         "the swipe also clicked the tile it started on")

    def test_a_tap_still_opens_the_tile(self):
        _tile, x, y = self._a_tile()
        route = self._route()
        self.handle.command("mouse", x + 4, y + 4)
        time.sleep(0.15)
        self.handle.command("mouse", x, y)
        time.sleep(0.2)
        self.handle.command("keydown", "MBTN_LEFT")
        time.sleep(0.1)
        self.handle.command("keyup", "MBTN_LEFT")
        self._wait(lambda: self._route() != route,
                   "a tap on a tile no longer opens it with touch on")


if __name__ == "__main__":
    unittest.main()
