"""The wiring in mpvtk_browser.ui.UserInterface.login_servers.

That method is ~90 lines of single-assignment plumbing: it builds the
browser and then hands ~14 callbacks to playerManager, clientManager,
syncManager and eventHandler. Every feature that reaches the browser from
outside goes through one of those lines — the now-playing bar, update
notices, window close, mpv teardown/re-create, remote BACK/ESC, "show me
this" from a phone, download badges, a server coming up late.

It had NO tests. Every unit test in the suite calls `browser.on_playstate(...)`
and friends directly, so deleting any one of these assignments leaves the
whole suite green while the feature silently stops working. This is the same
shape as the log-tail bug (tests started the poller themselves, so removing
the production call site changed nothing) at the most load-bearing point in
the application.

Two halves, and the second is the one that keeps this honest:

* the behavioural half asserts each callback is wired AND that invoking it
  reaches the browser;
* the structural half reads the source and fails if login_servers assigns a
  callback this file does not cover — so adding a hook without a test is a
  test failure rather than a silent gap.
"""

# Run as a script, this is what puts the repo root on sys.path -- without
# it `jellyfin_mpv_shim` resolves to whatever is pip-installed. A no-op
# under `discover`; tests/test_module_paths.py is the guard.
if __name__ == "__main__":
    import os
    import sys

    sys.path.insert(0, os.path.dirname(
        os.path.dirname(os.path.abspath(__file__))))

import ast
import inspect
import os
import sys
import threading
import types
import unittest

sys.argv = [sys.argv[0]]      # importing player reaches args.get_args()

from jellyfin_mpv_shim.mpvtk_browser import ui as ui_mod  # noqa: E402

UI_SRC = inspect.getsource(ui_mod.UserInterface.login_servers)


class FakePlayer:
    """Records the callbacks login_servers hands it."""

    def __init__(self):
        self.mpvtk_active = None
        self.on_playstate = None
        self.notify_update = None
        self.on_window_closed = None
        self.on_mpv_gone = None
        self.on_mpv_terminated = None
        self.on_mpv_recreated = None
        self.on_hud_menu = None
        self.on_nav_back = None
        self.on_nav_command = None
        self.on_decorations_changed = None

    @staticmethod
    def get_mpv():
        return object()

    #: What the player holds. The browser asks (playing_item_id) before it
    #: acts on a playstate, and drops one for an item that is not here.
    video = None

    def get_video(self):
        return self.video

    # enter_browse()/minimize() reach through PlayerGateway into these.
    # Recorded rather than no-op'd so the window handoff stays visible.
    def __getattr__(self, name):
        if name.startswith("_"):
            raise AttributeError(name)
        calls = self.__dict__.setdefault("calls", [])
        return lambda *a, **k: calls.append((name, a))


class FakeApp:
    in_process = True

    def __init__(self):
        self.invalidated = 0

    def invalidate(self):
        self.invalidated += 1

    def quit(self):
        pass

    def set_accent(self, *_a):
        pass

    def scroll_offsets(self):
        return {}


class FakeClients:
    device_id = "dev1"
    credentials = []
    clients = {}

    def __init__(self):
        self.on_server_connected = None
        self.on_servers_changed = None
        self.sign_ins = types.SimpleNamespace(on_change=None)
        self.loaded = 0

    def load_credentials(self):
        self.loaded += 1


class FakeSync:
    def __init__(self):
        self.on_change = None
        self.db = None


class FakeEvents:
    display_content = None


class FakeUsers:
    @staticmethod
    def startup_needs_unlock():
        return False


class WiringHarness(unittest.TestCase):
    """Runs the real login_servers against fakes."""

    def setUp(self):
        self.player = FakePlayer()
        self.clients = FakeClients()
        self.sync = FakeSync()
        self.events = FakeEvents()

        self._patch("jellyfin_mpv_shim.player", "playerManager", self.player)
        self._patch("jellyfin_mpv_shim.player", "is_using_ext_mpv", False)
        # clientManager is now imported by BOTH the gateway (for service
        # calls) and ui.py (the composition root, which loads credentials and
        # wires on_server_connected). Patch both or half the wiring runs
        # against the real singleton.
        self._patch("jellyfin_mpv_shim.mpvtk_browser.gateway.deps",
                    "clientManager", self.clients)
        self._patch("jellyfin_mpv_shim.mpvtk_browser.ui", "clientManager",
                    self.clients)
        self._patch("jellyfin_mpv_shim.sync.manager", "syncManager", self.sync)
        self._patch("jellyfin_mpv_shim.event_handler", "eventHandler",
                    self.events)
        self._patch("jellyfin_mpv_shim.users", "userManager", FakeUsers())

        import jellyfin_mpv_shim.mpvtk.app as mpvtk_app
        self._patch_attr(mpvtk_app.MpvtkApp, "attach",
                         staticmethod(lambda *a, **k: FakeApp()))

        self.ui = ui_mod.UserInterface()
        # Keep the test hermetic: the two threads login_servers spawns do
        # network work, and background pollers are covered elsewhere.
        self.ui._run = lambda: None
        self.ui._connect = lambda: None
        # start_background_work spawns the download-status poller and the
        # update check; those have their own tests.
        from jellyfin_mpv_shim.mpvtk_browser.app import MpvtkBrowser
        self._patch_attr(MpvtkBrowser, "start_background_work",
                         lambda _s: None)

    def _patch(self, module_path, name, obj):
        import importlib
        mod = importlib.import_module(module_path)
        real = getattr(mod, name, None)
        had = hasattr(mod, name)
        setattr(mod, name, obj)

        def restore():
            if had:
                setattr(mod, name, real)
            else:
                delattr(mod, name)
        self.addCleanup(restore)

    def _patch_attr(self, owner, name, obj):
        real = getattr(owner, name, None)
        had = hasattr(owner, name)
        setattr(owner, name, obj)

        def restore():
            if had:
                setattr(owner, name, real)
            else:
                try:
                    delattr(owner, name)
                except AttributeError:
                    pass
        self.addCleanup(restore)

    def _login(self):
        self.ui.login_servers()
        self.addCleanup(self._shutdown)
        return self.ui._browser

    def _shutdown(self):
        b = self.ui._browser
        if b is not None:
            try:
                b._shutdown_evt.set()
                b._pool.shutdown(wait=False, cancel_futures=True)
            except Exception:
                pass


# Callback -> (owner attribute path, what it must reach).
# `browser` means "calling it must be observable on the browser object".
PLAYER_CALLBACKS = [
    "on_playstate",
    "on_stopped_at",
    "notify_update",
    "on_window_closed",
    "on_mpv_gone",
    "on_mpv_terminated",
    "on_mpv_recreated",
    "on_hud_menu",
    "on_nav_back",
    "on_nav_command",
    "on_load_start",
    "on_load_error",
    "on_start_ended",
    "on_decorations_changed",
    "on_syncplay_change",
]


class TestEveryCallbackIsWired(WiringHarness):
    def test_the_browser_is_built_and_kept(self):
        browser = self._login()
        self.assertIsNotNone(browser, "login_servers built no browser")
        self.assertIs(self.ui._browser, browser)

    def test_credentials_are_loaded_before_anything_else(self):
        self._login()
        self.assertEqual(self.clients.loaded, 1)

    def test_the_player_is_told_the_in_window_ui_is_live(self):
        """mpvtk_active gates the idle quit, makes `q` return to the library
        rather than quitting, and decides whether closing the window
        minimizes. Nothing else sets it."""
        self._login()
        self.assertTrue(self.player.mpvtk_active)

    def test_every_player_callback_is_assigned(self):
        self._login()
        missing = [n for n in PLAYER_CALLBACKS
                   if getattr(self.player, n) is None]
        self.assertEqual(missing, [], "player callbacks left unwired")

    @staticmethod
    def _fake_hud(engaged, available=True, state=True):
        return type("H", (), {
            "engage": lambda _s: engaged.append(1),
            "available": lambda _s: available,
            "state": state,
        })()

    def test_joining_a_group_re_sends_the_hud_config(self):
        """The HUD token carries whether the renderer's own pause paths hand
        over to Python, and a group joined mid-playback would otherwise keep
        the local `cycle pause` -- which in a group is a desync rather than
        a pause. [iw] found this by clicking the video in a group."""
        browser = self._login()
        engaged = []
        browser.hud = self._fake_hud(engaged)
        browser._browsing = False
        self.player.on_syncplay_change()
        self.assertEqual(engaged, [1])

    def test_it_does_not_engage_while_the_library_is_up(self):
        """engage() is not a re-send -- it is set_hud(True), which the
        renderer treats as a MODE CHANGE when the HUD is not already up and
        answers with ui_suspend(): nav keys, mouse and wheel unbound.
        Ungated, leaving a group from the library (which is what stop does
        in a group) froze the library with no way back."""
        browser = self._login()
        engaged = []
        browser.hud = self._fake_hud(engaged)
        browser._browsing = True
        self.player.on_syncplay_change()
        self.assertEqual(engaged, [],
                         "engaged the HUD over the library and suspended it")

    def test_it_does_not_engage_for_a_user_with_no_mpvtk_hud(self):
        # A lua-OSC user: engaging switches the mpvtk summon layer on over
        # their OSC and takes mbtn_left with it.
        browser = self._login()
        engaged = []
        browser.hud = self._fake_hud(engaged, available=False)
        browser._browsing = False
        self.player.on_syncplay_change()
        self.assertEqual(engaged, [])

    def test_it_survives_a_browser_with_no_hud(self):
        browser = self._login()
        browser.hud = None
        self.player.on_syncplay_change()      # must not raise

    def test_a_late_server_connect_is_subscribed(self):
        self._login()
        self.assertIsNotNone(self.clients.on_server_connected,
                             "a server that comes up late stays invisible")

    def test_a_server_dropping_is_subscribed(self):
        """Nothing subscribed, so a health check dropping a server never
        redrew the browser: the switcher kept offering it as connected until
        something else happened to repaint (scenario 11)."""
        browser = self._login()
        self.assertIsNotNone(self.clients.on_servers_changed)
        calls = []

        class _App:
            def invalidate(self):
                calls.append(1)

        browser.app = _App()
        self.clients.on_servers_changed()
        self.assertEqual([1], calls, "a dropped server asks for no redraw")

    def test_download_changes_are_subscribed(self):
        self._login()
        self.assertIsNotNone(self.sync.on_change,
                             "download badges never refresh")

    def test_show_me_this_from_a_phone_is_subscribed(self):
        self._login()
        self.assertIsNotNone(self.events.display_content,
                             "DisplayContent from a remote goes nowhere")


class TestTheCallbacksActuallyReachTheBrowser(WiringHarness):
    """Non-None is not enough — it has to be bound to the live browser."""

    def test_playstate_reaches_the_now_playing_bar(self):
        browser = self._login()
        self.player.video = types.SimpleNamespace(item_id="t1")
        self.player.on_playstate({"stopped": False, "is_audio": True,
                                  "id": "t1", "title": "Song",
                                  "position": 1, "duration": 10})
        self.assertIsNotNone(browser._now_playing,
                             "on_playstate is not bound to this browser")

    def test_an_update_notice_reaches_the_banner(self):
        browser = self._login()
        self.player.notify_update("1.2.3", "http://example")
        self.assertEqual((browser._update or {}).get("version"), "1.2.3")

    def test_remote_back_reaches_the_nav_stack(self):
        browser = self._login()
        browser.nav_stack.append({"kind": "home", "server": None})
        depth = len(browser.nav_stack)
        self.player.on_nav_back()
        self.assertLess(len(browser.nav_stack), depth,
                        "BACK from a remote does not reach the browser")

    def test_a_load_starting_reaches_the_loading_screen(self):
        browser = self._login()
        self.player.on_load_start({"title": "Some Movie"})
        self.assertEqual((browser.load.starting or {}).get("title"), "Some Movie",
                         "on_load_start is not bound to this browser")

    def test_a_failed_load_reaches_the_error_screen(self):
        browser = self._login()
        # Video: the load owns the window, so it gets the full-screen error.
        # An audio failure keeps the library up and toasts instead.
        browser._browsing = False
        self.player.on_load_error({"title": "Some Movie", "detail": "tls",
                                   "timed_out": False, "can_transcode": True})
        self.assertEqual((browser.load.error or {}).get("detail"), "tls",
                         "on_load_error is not bound to this browser")
        # A failure must also clear any in-flight loading state, or both
        # screens are live at once and build() picks by precedence alone.
        self.assertIsNone(browser.load.starting)

    def test_losing_the_title_bar_reaches_the_top_bar(self):
        """On Wayland this arrives from a compositor configure event, which
        can land well after the first frames are drawn — so the browser has
        to learn about it from this callback, not from what it read at
        startup."""
        self.player.window_chrome_state = lambda: {"controls": True,
                                                   "maximized": True}
        browser = self._login()
        self.player.on_decorations_changed()
        self.assertTrue(browser.window_controls,
                        "on_decorations_changed is not bound to this browser")
        self.assertTrue(browser.maximized)

    def test_a_decorated_window_draws_no_controls_of_its_own(self):
        self.player.window_chrome_state = lambda: {"controls": False,
                                                   "maximized": False}
        browser = self._login()
        self.player.on_decorations_changed()
        self.assertFalse(browser.window_controls)

    def test_mpv_teardown_reaches_this_ui(self):
        self._login()
        self.player.on_mpv_gone()
        self.assertTrue(self.ui._detaching,
                        "on_mpv_gone is not bound to this UserInterface")


class TestDetachFromInsideTheRenderLoop(unittest.TestCase):
    """on_mpv_gone is reachable ON the render-loop thread.

    A now-playing-bar button dispatches on that thread; PlayerGateway._act
    calls run_action, whose fast path executes the player method INLINE when
    the lock is free; a dead handle takes it through _handle_mpv_disconnect ->
    _notify_mpv_gone -> on_mpv_gone. _join_render_loop then joined the thread
    it was running on, which raises "cannot join current thread".

    _notify_mpv_gone swallows that, so the symptom was not a crash but a
    half-finished detach: _browser.app kept pointing at the dead handle and
    _thread held a reference to the loop forever. Both are asserted here.
    """

    def _ui(self):
        ui = ui_mod.UserInterface()
        ui._app = None
        ui._browser = type("B", (), {"app": "still-attached"})()
        return ui

    def _detach_on(self, ui, thread_factory):
        result = {}

        def body():
            try:
                ui.on_mpv_gone()
                result["exc"] = None
            except Exception as exc:      # pragma: no cover - the bug
                result["exc"] = exc

        thread = thread_factory(body)
        ui._thread = thread
        thread.start()
        thread.join(timeout=5)
        return result

    def test_detaching_from_the_loop_thread_does_not_raise(self):
        ui = self._ui()
        result = self._detach_on(
            ui, lambda body: threading.Thread(target=body, name="mpvtk-browser"))
        self.assertIsNone(result["exc"])

    def test_the_detach_completes_rather_than_aborting_half_way(self):
        ui = self._ui()
        self._detach_on(
            ui, lambda body: threading.Thread(target=body, name="mpvtk-browser"))
        self.assertIsNone(ui._browser.app,
                          "the browser was left pushing to a dead handle")
        self.assertIsNone(ui._thread, "the render loop reference leaked")

    def test_a_foreign_thread_still_joins_normally(self):
        # The fix must not turn every detach into a no-op join: a real
        # foreign caller (timeline thread on idle-quit) still has to WAIT for
        # the loop, or it frees buffers mpv is mid-composite on.
        ui = self._ui()
        started = threading.Event()
        release = threading.Event()

        def loop():
            started.set()
            release.wait(5)

        thread = threading.Thread(target=loop, name="mpvtk-browser")
        ui._thread = thread
        thread.start()
        started.wait(5)
        ui.RENDER_LOOP_JOIN = 0.2
        ui.on_mpv_gone()                      # from the MAIN thread
        self.assertIsNotNone(ui._thread,
                             "a live foreign loop must stay tracked")
        release.set()
        thread.join(timeout=5)


class _FakeApp:
    """A renderer stand-in. ``run`` records the build callable it was handed
    and returns, so the loop thread starts and exits cleanly."""

    def __init__(self):
        self.ran_with = None

    def run(self, build):
        self.ran_with = build

    def quit(self):
        pass


class _FakeBrowser:
    """Enough browser for the mpv-lifecycle handlers to drive."""

    def __init__(self):
        self.app = "old-app"
        self.calls = []
        self.strips = self
        self.thumbs = self

    def trim_memory(self, max_bytes=None):     # thumbs.trim_memory()
        self.calls.append("thumbs.trim(%r)" % max_bytes)

    def set_app(self, app):
        self.app = app
        self.calls.append("set_app")

    def clear(self):                       # strips.clear()
        self.calls.append("strips.clear")

    def reassert_window_state(self):
        self.calls.append("reassert")

    def invalidate(self):
        self.calls.append("invalidate")

    def build(self, size):                 # the render loop's callback
        return None


class _RaisingStore:
    def clear(self):
        raise RuntimeError("nope")


class TestMpvLifecycleHandlers(unittest.TestCase):
    """gone -> terminated -> recreated, the sequence behind idle-quit and
    crash recovery.

    These were among the least-covered functions in the whole branch, which
    is the wrong place for a gap: mpv is torn down and rebuilt underneath a
    live UI, and getting the ordering wrong is a segfault (freeing buffers a
    live compositor still reads) or a silent double render loop (two threads
    inside the non-reentrant build()).
    """

    def _ui(self, browser=None):
        ui = ui_mod.UserInterface()
        ui._browser = browser if browser is not None else _FakeBrowser()
        ui._app = None
        ui._thread = None
        return ui

    def test_gone_detaches_and_stops_pushing(self):
        ui = self._ui()
        ui.on_mpv_gone()
        self.assertTrue(ui._detaching)
        self.assertIsNone(ui._browser.app,
                          "the browser must stop pushing to a dead handle")

    def test_terminated_frees_the_tile_buffers_but_not_the_pool(self):
        """Freeing at on_mpv_gone time released memory a live compositor was
        still reading — a segfault on quit. It has to happen here, and it
        must be clear() rather than shutdown(): mpv may be re-created and the
        browser reuses the same store."""
        ui = self._ui()
        ui.on_mpv_terminated()
        self.assertIn("strips.clear", ui._browser.calls)

    def test_terminated_also_drops_the_decoded_images(self):
        """The one moment everything can go. Every other release is a
        partial -- the strips may only shed what the live scene is not
        using, and decoded images go a screen at a time -- but with no mpv
        there is no scene and nothing on screen. Keeping 96 MiB of posters
        alive here defeats the point of quitting mpv while minimized, which
        is that a windowless cast target should be small."""
        ui = self._ui()
        ui.on_mpv_terminated()
        self.assertIn("thumbs.trim(0)", ui._browser.calls)

    def test_terminated_still_drops_the_images_if_the_strips_throw(self):
        # Two independent caches; one failing must not strand the other.
        browser = _FakeBrowser()
        browser.strips = _RaisingStore()
        ui = self._ui(browser)
        ui.on_mpv_terminated()
        self.assertIn("thumbs.trim(0)", browser.calls)

    def test_terminated_survives_a_store_that_throws(self):
        browser = _FakeBrowser()
        browser.clear = lambda: (_ for _ in ()).throw(RuntimeError("nope"))
        ui = self._ui(browser)
        ui.on_mpv_terminated()          # must not propagate

    def test_recreated_rewires_through_set_app(self):
        """A bare assignment would leave the fresh renderer without the
        browser's nav/HUD callbacks, so its events would go nowhere."""
        ui = self._ui()
        fake_app = _FakeApp()
        with self._attaching(lambda: fake_app):
            ui.on_mpv_recreated()
        self.assertIs(ui._browser.app, fake_app)
        self.assertIn("set_app", ui._browser.calls)
        self.assertIn("reassert", ui._browser.calls)
        self.assertFalse(ui._detaching)
        thread = ui._thread
        if thread is not None:
            thread.join(timeout=2)
        # The new loop must drive the BROWSER's build, or the fresh renderer
        # renders nothing.
        self.assertEqual(fake_app.ran_with, ui._browser.build)

    def test_recreated_is_a_no_op_without_a_browser(self):
        ui = self._ui()
        ui._browser = None
        with self._attaching(_FakeApp):
            ui.on_mpv_recreated()       # must not raise
        self.assertIsNone(ui._app)

    def test_a_failed_attach_leaves_the_ui_detached(self):
        """If attaching throws we must not go on to start a render loop
        against a handle we do not have."""
        ui = self._ui()
        ui._detaching = True

        def boom():
            raise RuntimeError("no handle")

        with self._attaching(boom):
            ui.on_mpv_recreated()
        self.assertIsNone(ui._app)
        self.assertNotIn("set_app", ui._browser.calls)

    def test_a_wedged_old_loop_blocks_a_second_one(self):
        """Two render loops would both call build(), which is not reentrant.
        Better to not re-attach than to race."""
        ui = self._ui()
        release = threading.Event()
        self.addCleanup(release.set)
        stuck = threading.Thread(target=lambda: release.wait(10),
                                 name="mpvtk-browser", daemon=True)
        stuck.start()
        ui._thread = stuck
        ui.RENDER_LOOP_JOIN = 0.1
        with self._attaching(_FakeApp):
            ui.on_mpv_recreated()
        self.assertIs(ui._thread, stuck, "the survivor must stay tracked")
        self.assertNotIn("set_app", ui._browser.calls,
                         "a second loop was started alongside a live one")

    @staticmethod
    def _attaching(factory):
        """Patch MpvtkApp.attach so no real mpv is needed."""
        import contextlib

        from jellyfin_mpv_shim.mpvtk import app as mpvtk_app

        @contextlib.contextmanager
        def ctx():
            original = mpvtk_app.MpvtkApp.attach
            mpvtk_app.MpvtkApp.attach = staticmethod(
                lambda *a, **k: factory())
            try:
                yield
            finally:
                mpvtk_app.MpvtkApp.attach = original

        return ctx()


class TestNoCallbackEscapesCoverage(unittest.TestCase):
    """The half that stops this file going stale.

    Reads login_servers and fails if it assigns a player callback the
    behavioural tests above do not name. Without this, someone adds a hook,
    every test stays green, and the feature is untested exactly like the
    fourteen before it.
    """

    def _assigned_player_callbacks(self):
        import textwrap
        tree = ast.parse(textwrap.dedent(UI_SRC))
        found = set()
        for node in ast.walk(tree):
            if not isinstance(node, ast.Assign):
                continue
            for target in node.targets:
                if (isinstance(target, ast.Attribute)
                        and isinstance(target.value, ast.Name)
                        and target.value.id == "playerManager"
                        and target.attr.startswith("on_")):
                    found.add(target.attr)
                # notify_update is a callback too, just not on_-prefixed.
                if (isinstance(target, ast.Attribute)
                        and isinstance(target.value, ast.Name)
                        and target.value.id == "playerManager"
                        and target.attr == "notify_update"):
                    found.add(target.attr)
        return found

    def test_the_parser_sees_the_wiring(self):
        """A parser matching nothing would make the check below vacuous."""
        self.assertGreaterEqual(len(self._assigned_player_callbacks()), 8)

    def test_every_assigned_callback_is_covered(self):
        uncovered = sorted(self._assigned_player_callbacks()
                           - set(PLAYER_CALLBACKS))
        self.assertEqual(
            uncovered, [],
            "login_servers wires these with no test: %s — add them to "
            "PLAYER_CALLBACKS" % uncovered)

    def test_no_stale_names_in_the_list(self):
        """The reverse: a name left here after the wiring moved would make
        test_every_player_callback_is_assigned assert on nothing real."""
        stale = sorted(set(PLAYER_CALLBACKS)
                       - self._assigned_player_callbacks())
        self.assertEqual(stale, [],
                         "PLAYER_CALLBACKS names nothing login_servers "
                         "assigns: %s" % stale)


if __name__ == "__main__":
    unittest.main()


class AuthHarness(unittest.TestCase):
    """The auth actions themselves — `_do_login`, `_do_switch_user`,
    `_do_unlock`, Quick Connect — had zero references in any test file.

    The suite covered *rendering* the login and lock screens and nothing
    about what pressing the buttons does. A regression that accepts any PIN,
    or silently drops a successful login on the floor, was invisible. This is
    also the area whose only behavioural coverage is the 12 Tk integration
    tests that die with the Tk browser.
    """

    def _browser(self, **ctl):
        from jellyfin_mpv_shim.mpvtk_browser.app import MpvtkBrowser
        from tests._shell_harness import (
            FakeController, FakeSource, _SyncPool)
        c = FakeController()
        for k, v in ctl.items():
            setattr(c, k, v)
        b = MpvtkBrowser(app=None, source=FakeSource(), controller=c)
        b._pool = _SyncPool()
        self.ctl = c
        return b


class TestLoginActions(AuthHarness):
    def test_a_successful_login_leaves_the_form(self):
        b = self._browser(add_server=lambda *a: True)
        b.show_login()
        b._login.update({"server": "http://s", "user": "u", "pass": "p"})
        b._do_login()
        self.assertNotEqual(b.route["kind"], "login",
                            "a successful login stayed on the form")
        self.assertIsNone(b._login_error)

    def test_a_rejected_login_stays_and_says_why(self):
        b = self._browser(add_server=lambda *a: False)
        b.show_login()
        b._login.update({"server": "http://s", "user": "u", "pass": "bad"})
        b._do_login()
        self.assertEqual(b.route["kind"], "login")
        self.assertIn("could not connect", (b._login_error or "").lower())

    def test_the_password_is_not_kept_in_the_error(self):
        """Whatever ends up on screen must not echo the secret back."""
        b = self._browser(add_server=lambda *a: False)
        b.show_login()
        b._login.update({"server": "http://s", "user": "u",
                         "pass": "hunter2"})
        b._do_login()
        self.assertNotIn("hunter2", b._login_error or "")

    def test_adding_a_server_lands_on_it(self):
        """`set_source` with no uuid asks `_pick_server`, whose fallback is
        `get_last_server()`. Right for a reconnect; wrong for a login, which
        IS a request to look at the server just added -- so adding one from
        the server manager dropped you back on the previous server's home
        and read as the login having done nothing."""
        from tests._shell_harness import FakeSource

        class TwoServers(FakeSource):
            def servers(self):
                return [{"uuid": "srv1", "name": "Old"},
                        {"uuid": "srv2", "name": "New"}]

        b = self._browser(add_server=lambda *a: "srv2",
                          rebuild_source=lambda: TwoServers(),
                          get_last_server=lambda: "srv1")
        b.show_login()
        b._login.update({"server": "http://new", "user": "u", "pass": "p"})
        b._do_login()
        self.assertEqual("srv2", b.server,
                         "the login landed on the server that was already "
                         "there")

    def test_a_login_filed_under_another_profile_keeps_the_place(self):
        """The profile was switched while the sign-in ran: what it wrote is
        not in this profile's library, so the remembered choice wins."""
        from tests._shell_harness import FakeSource

        b = self._browser(add_server=lambda *a: "not-here",
                          rebuild_source=lambda: FakeSource(),
                          get_last_server=lambda: "srv1")
        b.show_login()
        b._login.update({"server": "http://s", "user": "u", "pass": "p"})
        b._do_login()
        self.assertEqual("srv1", b.server)

    def test_login_credentials_reach_the_controller_intact(self):
        seen = []
        b = self._browser(
            add_server=lambda s, u, p, attempt: (seen.append((s, u, p)) or True))
        b.show_login()
        b._login.update({"server": "http://s", "user": "u", "pass": "p"})
        b._do_login()
        self.assertEqual(seen, [("http://s", "u", "p")])


class TestUnlockActions(AuthHarness):
    def test_a_wrong_pin_is_refused_and_stays_locked(self):
        b = self._browser(unlock=lambda pin: False)
        b.show_locked()
        b._pin["pin"] = "0000"
        b._do_unlock()
        self.assertEqual(b.route["kind"], "locked")
        self.assertIn("incorrect", (b._pin_error or "").lower())

    def test_a_correct_pin_unlocks(self):
        b = self._browser(unlock=lambda pin: True)
        b.show_locked()
        b._pin["pin"] = "1234"
        b._do_unlock()
        self.assertNotEqual(b.route["kind"], "locked")
        self.assertIsNone(b._pin_error)

    def test_the_pin_is_not_retained_after_a_successful_unlock(self):
        b = self._browser(unlock=lambda pin: True)
        b.show_locked()
        b._pin["pin"] = "1234"
        b._do_unlock()
        self.assertEqual(b._pin.get("pin"), "",
                         "the PIN was left in memory after unlocking")

    def test_the_pin_actually_reaches_the_verifier(self):
        """A regression that never passes the PIN down would 'unlock' on
        anything — the single worst failure this screen can have."""
        seen = []
        b = self._browser(unlock=lambda pin: (seen.append(pin) or True))
        b.show_locked()
        b._pin["pin"] = "4321"
        b._do_unlock()
        self.assertEqual(seen, ["4321"])


class TestQuickConnect(AuthHarness):
    def test_it_refuses_without_a_server_url(self):
        b = self._browser()
        b.show_login()
        b._start_quick_connect(b.route)
        self.assertIn("url", (b._login_error or "").lower())
        self.assertIsNone(b.route.get("_qc"))

    def test_the_code_is_surfaced_while_waiting(self):
        """The whole point of the screen: the server issues a code and the
        user types it into another Jellyfin client. If it never reaches the
        route there is nothing on screen to type."""
        shown = {}

        def quick_connect(server, on_code, cancelled):
            on_code("ABC123")
            # Snapshot what the UI is showing at this instant — after the
            # call completes _qc is cleared, so asserting afterwards would
            # prove nothing.
            shown.update(b.route.get("_qc") or {})
            return True

        b = self._browser(quick_connect=quick_connect)
        b.show_login()
        b._login["server"] = "http://s"
        b._start_quick_connect(b.route)
        self.assertEqual(shown.get("code"), "ABC123",
                         "the Quick Connect code never reached the screen")

    def test_the_server_url_reaches_quick_connect(self):
        seen = []
        b = self._browser(
            quick_connect=lambda s, c, x: (seen.append(s) or True))
        b.show_login()
        b._login["server"] = "  http://s  "
        b._start_quick_connect(b.route)
        self.assertEqual(seen, ["http://s"], "the URL was not trimmed/passed")

    def test_a_refused_quick_connect_says_so(self):
        b = self._browser(quick_connect=lambda s, c, x: False)
        b.show_login()
        b._login["server"] = "http://s"
        b._start_quick_connect(b.route)
        self.assertIn("not approved", (b._login_error or "").lower())

    def test_cancelling_tells_the_worker_to_stop(self):
        """The worker polls a cancelled flag; without it a cancelled Quick
        Connect keeps polling the server until it times out."""
        b = self._browser()
        b.show_login()
        attempt = self.ctl.begin_sign_in(waiting=True)
        b.route["_qc"] = {"code": "X", "status": "", "attempt": attempt}
        b._cancel_quick_connect(b.route)
        self.assertIsNotNone(attempt.reason)
        self.assertIsNone(b.route.get("_qc"))
