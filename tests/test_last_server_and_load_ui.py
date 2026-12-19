"""The remembered server, and the browser's loading / failure screens.

Both exist because of the same class of problem: state the user can see was
being decided by whatever happened to come first. The default server was
"whichever connected first" (connection order sorts by network locality, so
it changed between launches), and a playback start showed a blank window
whether it was loading or had already failed.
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
import time
import unittest
from unittest import mock

sys.argv = [sys.argv[0]]      # importing the browser reaches args.get_args()

from jellyfin_mpv_shim.mpvtk.layout import layout  # noqa: E402
from jellyfin_mpv_shim.mpvtk.widgets import Busy  # noqa: E402
from jellyfin_mpv_shim.mpvtk_browser import home_sections
from jellyfin_mpv_shim.mpvtk_browser.app import MpvtkBrowser  # noqa: E402
from jellyfin_mpv_shim.users import UserManager  # noqa: E402


class FakeSource:
    def __init__(self, servers):
        self._servers = servers

    def servers(self):
        return list(self._servers)

    def get_libraries(self, server_uuid):
        return []

    def get_home_prefs(self, server_uuid, refresh=False):
        return list(home_sections.DEFAULT_LAYOUT), frozenset()

    def get_home_rows(self, server_uuid, libraries=None, sections=None,
                      layout=None, latest_excludes=None):
        return []


class FakeController:
    """Records what the browser asked the shim to persist / retry."""

    def __init__(self, last_server=None):
        self.last_server = last_server
        self.saved = []
        self.retries = []
        self.cancelled = False

    def get_last_server(self):
        return self.last_server

    def set_last_server(self, uuid):
        self.saved.append(uuid)
        self.last_server = uuid

    def retry_playback(self, force_transcode=False):
        self.retries.append(force_transcode)
        return True

    def cancel_load(self):
        self.cancelled = True
        return True

    # The browser touches these on browse/yield transitions.
    def on_browse_enter(self, page=True):
        pass

    def on_browse_leave(self):
        pass

    def use_hud(self):
        return False


SERVERS = [{"uuid": "srv1", "name": "First"},
           {"uuid": "srv2", "name": "Second"}]


def build_browser(controller, servers=SERVERS):
    return MpvtkBrowser(None, FakeSource(servers), controller=controller)


class RememberedServerTest(unittest.TestCase):
    def test_the_remembered_server_wins_over_connection_order(self):
        b = build_browser(FakeController(last_server="srv2"))
        self.assertEqual(b.server, "srv2")

    def test_falls_back_to_the_first_when_nothing_is_remembered(self):
        self.assertEqual(build_browser(FakeController()).server, "srv1")

    def test_a_remembered_server_that_is_gone_falls_back(self):
        """It may have been removed, or simply be down this launch — either
        way the browser must not open on a server that isn't there."""
        b = build_browser(FakeController(last_server="deleted-server"))
        self.assertEqual(b.server, "srv1")

    def test_no_servers_yields_no_selection(self):
        b = build_browser(FakeController(last_server="srv2"), servers=[])
        self.assertIsNone(b.server)

    def test_an_explicit_request_still_wins(self):
        """set_source passes a server through on reconnect; that must not be
        overridden by the remembered one."""
        c = FakeController(last_server="srv2")
        b = MpvtkBrowser(None, FakeSource(SERVERS), controller=c,
                         server_uuid="srv1")
        self.assertEqual(b.server, "srv1")

    def test_switching_servers_persists_the_choice(self):
        c = FakeController()
        b = build_browser(c)
        b._switch_server("srv2")
        self.assertEqual(c.saved, ["srv2"],
                         "the switch was not remembered for next launch")

    def test_a_controller_without_the_methods_is_tolerated(self):
        """Offline (controller=None) and the stub controllers in other tests
        must not start raising."""
        b = MpvtkBrowser(None, FakeSource(SERVERS), controller=None)
        self.assertEqual(b.server, "srv1")
        b._remember_server("srv2")   # must not raise


class LastServerStorageTest(unittest.TestCase):
    """Storage is per-user: with multiple profiles, a shared value would send
    one user to another's server."""

    def _manager(self, tmpdir):
        import jellyfin_mpv_shim.users as users_module

        mgr = UserManager()
        mgr._path = lambda: tmpdir + "/users.json"
        mgr.users = [users_module.UserManager._new_user("A", is_default=True),
                     users_module.UserManager._new_user("B")]
        mgr.active_id = mgr.users[0]["id"]
        mgr._loaded = True
        return mgr

    def test_round_trips_for_the_active_user(self):
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            mgr = self._manager(d)
            self.assertIsNone(mgr.get_last_server())
            mgr.set_last_server("srv2")
            self.assertEqual(mgr.get_last_server(), "srv2")

    def test_each_user_keeps_their_own(self):
        import tempfile

        with tempfile.TemporaryDirectory() as d:
            mgr = self._manager(d)
            mgr.set_last_server("srv1")
            mgr.active_id = mgr.users[1]["id"]
            self.assertIsNone(mgr.get_last_server(),
                              "the second user inherited the first's server")
            mgr.set_last_server("srv2")
            mgr.active_id = mgr.users[0]["id"]
            self.assertEqual(mgr.get_last_server(), "srv1")

    def test_an_older_users_file_without_the_key_normalizes(self):
        self.assertIsNone(
            UserManager._normalize({"id": "u1", "name": "A"})["last_server"])


class NonPlaybackFailureIsAToastTest(unittest.TestCase):
    """A failure that never took the window (audio, with the library still on
    screen) must not knock the user out of the page they are using. The
    full-screen error is reserved for a failure that owns the window."""

    def setUp(self):
        self.browser = build_browser(FakeController())
        self.browser._browsing = True      # audio: the library stays up

    def test_an_audio_failure_toasts_instead_of_knocking_out(self):
        self.browser.load.on_load_error({"title": "Some Song",
                                    "detail": "tls: Error decoding",
                                    "timed_out": False, "can_transcode": True})
        self.assertIsNone(self.browser.load.error,
                          "a failed track took over the whole window")
        self.assertIn("Some Song", self.browser.status)
        self.assertIn("tls: Error decoding", self.browser.status)

    def test_the_library_is_still_what_renders(self):
        self.browser.load.on_load_error({"title": "Some Song", "timed_out": True,
                                    "can_transcode": False})
        self.assertTrue(self.browser._browsing)

    def test_a_timeout_toast_says_timed_out(self):
        self.browser.load.on_load_error({"title": "S", "timed_out": True,
                                    "can_transcode": False})
        self.assertIn("Timed out", self.browser.status)


class LoadingAndFailureScreenTest(unittest.TestCase):
    def setUp(self):
        self.controller = FakeController()
        self.browser = build_browser(self.controller)
        self.browser._browsing = False      # yielded to video, as during a load

    def _text(self):
        """Every string in the rendered scene."""
        scene = self.browser.build((1280, 720))
        found = []
        layout(scene, 1280, 720)

        def walk(node):
            text = getattr(node, "text", None)
            if isinstance(text, str):
                found.append(text)
            for child in (getattr(node, "children", None) or []):
                walk(child)

        walk(scene)
        return found

    def _slow(self, browser=None):
        """Age the in-flight load past the spinner's grace period."""
        b = browser or self.browser
        if b.load.starting is not None:
            b.load.starting["at"] = time.time() - (b.SPINNER_DELAY + 1)
        return b

    def _has_spinner(self):
        scene = self.browser.build((1280, 720))
        found = []

        def walk(node):
            if isinstance(node, Busy):
                found.append(node)
            for child in (getattr(node, "children", None) or []):
                walk(child)

        walk(scene)
        return bool(found)

    def test_a_stopped_push_mid_load_keeps_the_window(self):
        """The flash the user sees as blank -> library -> player.

        `_video` is unset for the whole of a load, so the player reported
        every incidental push during one as "stopped" -- and this branch read
        that as "playback ended" and called enter_browse(). The library came
        back over the start, took the spinner with it, and re-read Home while
        it was there. The player suppresses those pushes now; this is the
        second lock, for a stop reported from anywhere else.
        """
        b = self.browser
        b.load.on_load_start({"title": "Some Movie"})
        b.on_playstate({"stopped": True})
        self.assertFalse(b._browsing,
                         "a stopped push mid-load returned to the library")
        self.assertIsNotNone(b.load.starting,
                             "the in-flight load was forgotten")

    def test_the_spinner_survives_a_stopped_push(self):
        """The same, one layer up: what the user is actually looking at."""
        b = self.browser
        b.load.on_load_start({"title": "Some Movie"})
        self._slow()
        self.assertTrue(self._has_spinner(), "fixture: no spinner to lose")
        b.on_playstate({"stopped": True})
        self.assertTrue(self._has_spinner(),
                        "a stopped push mid-load took the spinner away")

    def test_a_cancel_from_outside_the_screen_lets_the_stop_through(self):
        """A Stop from the phone, a key or the bar cancels a start through
        the player alone (`request_stop`), never this screen's Cancel. The
        player says so first; the stopped push after it then returns to the
        library instead of being held off by the start it cancelled. Three
        starts in a row, so nothing carries into the next."""
        b = self.browser
        for n in range(1, 4):
            b.load.on_load_start({"title": "Movie %d" % n, "start": n})
            b._browsing = False
            with mock.patch.object(b.load, "_invalidate") as repaint:
                b.load.on_start_ended({"start": n, "outcome": "cancelled"})
            repaint.assert_called()
            b.on_playstate({"stopped": True})
            self.assertIsNone(b.load.starting, n)
            self.assertTrue(b._browsing,
                            "the cancelled start kept its loading screen")

    def test_a_newer_start_keeps_its_spinner(self):
        """Which start a spinner is, by the player's count, never the clock:
        clicked after start 5 was minted, or already named start 6, it is
        not start 5's to clear. Clicked before, it is."""
        b = self.browser
        for kept in ({"after": 5, "start": None}, {"after": 5, "start": 6},
                     {"after": 0, "start": 6}):
            with self.subTest(**kept):
                b.load.begin("Next Movie")
                b.load.starting.update(kept)
                b.load.on_start_ended({"start": 5, "outcome": "cancelled"})
                self.assertIsNotNone(b.load.starting,
                                     "an older start took this spinner")
        for cleared in ({"after": 4, "start": None},
                        {"after": 4, "start": 5}):
            with self.subTest(**cleared):
                b.load.begin("This Movie")
                b.load.starting.update(cleared)
                with mock.patch.object(b.load, "_invalidate") as repaint:
                    b.load.on_start_ended({"start": 5,
                                           "outcome": "cancelled"})
                self.assertIsNone(b.load.starting)
                repaint.assert_called()

    def test_an_unplayable_start_returns_with_a_status(self):
        """No error screen: its Retry would fail the same way."""
        b = self.browser
        b.load.begin("Virtual Episode")
        own = b.load.starting["after"] + 1
        with mock.patch.object(b, "invalidate") as repaint:
            b.load.on_start_ended({"start": own, "outcome": "unplayable",
                                   "title": "Virtual Episode"})
        repaint.assert_called()
        self.assertIn("Virtual Episode", b.status)
        self.assertIsNone(b.load.starting)
        self.assertIsNone(b.load.error)
        b.on_playstate({"stopped": True})
        self.assertTrue(b._browsing)

    def test_another_start_ends_the_spinner_safely(self):
        """Until the player names it, the click's start is a guess (the
        first minted after the click; docs/do-not-fix.md F71). An older
        start's end is ignored; any other clears the spinner to the library
        with a status line, never the click's error screen, and never
        leaves it up: the start it replaced says nothing."""
        b = self.browser
        b.load.begin("This Movie")
        b.load.starting["after"] = 5
        b.load.on_start_ended({"start": 4, "outcome": "cancelled"})
        self.assertIsNotNone(b.load.starting, "an older start took it")
        b.load.on_load_start({"title": "Old Song", "start": 3})
        self.assertEqual("This Movie", b.load.starting["title"],
                         "an older start took the click's spinner")
        with mock.patch.object(b.load, "_invalidate") as repaint:
            b.load.on_start_ended({"start": 7, "outcome": "failed",
                                   "title": "Song"})
        self.assertIsNone(b.load.starting, "the spinner was stranded")
        self.assertIsNone(b.load.error, "another start took the error screen")
        self.assertIn("Song", b.status)
        b.on_playstate({"stopped": True})
        self.assertTrue(b._browsing)

    def test_a_click_that_starts_nothing_says_so(self):
        """No client and no copy, no video, or the item failed to build: no
        start exists to end the spinner, so the player says it for the
        click, and the status names what was clicked."""
        b = self.browser
        b.load.begin("Offline Film")
        b.load.on_start_ended({"outcome": "unplayable", "click": True})
        self.assertIsNone(b.load.starting)
        self.assertIn("Offline Film", b.status)
        b.on_playstate({"stopped": True})
        self.assertTrue(b._browsing)
        # ...but not over a start that has since taken the spinner.
        b.load.begin("Film")
        b.load.on_load_start({"title": "Film", "start": 9})
        b.load.on_start_ended({"outcome": "unplayable", "click": True})
        self.assertIsNotNone(b.load.starting)

    def test_a_start_nobody_clicked_fails_to_the_library(self):
        """C2 (owner, 2026-12-20, "Back to library"): episode two of a queue
        fails while the player UI may not be drawing; an error screen would
        be an empty window. A clicked start keeps its error screen."""
        b = self.browser
        b._browsing = False
        b.load.on_load_start({"title": "Episode 2", "start": 7})
        b.load.on_start_ended({"start": 7, "outcome": "failed",
                               "title": "Episode 2", "detail": "refused"})
        self.assertIsNone(b.load.error)
        self.assertIn("Episode 2", b.status)
        b.on_playstate({"stopped": True})
        self.assertTrue(b._browsing, "the library did not come back")
        b.load.begin("Clicked Film")
        own = b.load.starting["after"] + 1
        b.load.on_start_ended({"start": own, "outcome": "failed",
                               "title": "Clicked Film"})
        self.assertIsNotNone(b.load.error, "a clicked failure lost its Retry")

    def test_a_stop_with_no_load_in_flight_still_returns_to_browse(self):
        """The guard must not swallow the ordinary end of playback."""
        b = self.browser
        b.load.reset()
        b.on_playstate({"stopped": True})
        self.assertTrue(b._browsing,
                        "playback ended and the library never came back")

    def test_a_load_in_flight_shows_a_spinner(self):
        """Busy animates renderer-side, so it can sit through a 30s stall
        without costing a single repaint from here."""
        self.browser.load.on_load_start({"title": "Some Movie"})
        self._slow()
        self.assertTrue(self._has_spinner(),
                        "a slow load shows no spinner")

    def test_a_second_load_still_gets_its_spinner(self):
        """The timer slot holds one thread, so a start beginning while one is
        pending has its own arm dropped. A flat sleep would then fire early
        against the new load, find it not yet due, and schedule nothing
        further — that load then never showed a spinner however long it ran.
        """
        b = self.browser
        b.load.on_load_start({"title": "First"})
        first_timer = b._spinner_timer
        self.assertIsNotNone(first_timer, "no spinner timer was armed")

        # A second start lands while the first timer is still pending.
        b.load.starting = None
        b.load.on_load_start({"title": "Second"})
        # Whether or not a fresh thread was started, the pending one must
        # keep waiting until THIS load is due rather than firing early.
        self._slow()
        self.assertTrue(self._has_spinner(),
                        "the second load never got a spinner")

    def test_the_timer_stops_waiting_when_the_load_resolves(self):
        b = self.browser
        b.load.on_load_start({"title": "Movie"})
        b.on_playstate({"stopped": False, "is_audio": False, "id": "m1",
                        "title": "Movie", "position": 1, "duration": 100})
        timer = b._spinner_timer
        if timer is not None:
            timer.join(5)
            self.assertFalse(timer.is_alive(),
                             "the spinner timer outlived the load")

    def test_a_quick_load_never_flashes_a_spinner(self):
        """Most starts land well inside the grace period, and a spinner that
        appears and vanishes reads worse than the brief nothing it
        replaces."""
        self.browser.load.on_load_start({"title": "Some Movie"})
        self.assertFalse(self._has_spinner(),
                         "the spinner flashed up on a fast load")

    def test_no_spinner_once_playback_reports_in(self):
        self.browser.load.on_load_start({"title": "Some Movie"})
        self._slow()
        self.browser.on_playstate({"stopped": False, "is_audio": False,
                                   "id": "m1", "title": "Some Movie",
                                   "position": 1, "duration": 100})
        self.assertFalse(self._has_spinner(),
                         "the spinner outlived the load")

    def test_no_spinner_on_the_error_screen(self):
        self.browser.load.on_load_error({"title": "X", "timed_out": True,
                                    "can_transcode": True})
        self.assertFalse(self._has_spinner(),
                         "a failed load must not look like it is still trying")

    def test_the_spinner_is_named_at_click_time(self):
        """_start runs on the click; on_load_start only lands after the
        PlaybackInfo round trip, which is itself part of the wait."""
        self.browser._start(audio=False, title="Clicked Movie")
        self.assertEqual((self.browser.load.starting or {}).get("title"),
                         "Clicked Movie")

    def test_starting_playback_does_not_yield_the_window_yet(self):
        """The yield blanks our scene (HUD mode is attached-but-blank), so
        yielding at play intent is what made the load show nothing."""
        b = build_browser(FakeController())
        b._browsing = True
        b._start(audio=False, title="Movie")
        self.assertIsNotNone(b.load.starting)
        self._slow(b)
        self.assertTrue(self._scene_has_spinner(b),
                        "the spinner was thrown away by an early yield")

    def test_the_window_is_handed_off_once_playback_reports_in(self):
        b = build_browser(FakeController())
        b._browsing = True
        b._start(audio=False, title="Movie")
        b.on_playstate({"stopped": False, "is_audio": False, "id": "m1",
                        "title": "Movie", "position": 1, "duration": 100})
        self.assertIsNone(b.load.starting)
        self.assertFalse(b._browsing, "the window was never yielded to video")
        self.assertFalse(self._scene_has_spinner(b),
                         "the spinner is still covering the picture")

    @staticmethod
    def _scene_has_spinner(b):
        scene = b.build((1280, 720))
        found = []

        def walk(node):
            if isinstance(node, Busy):
                found.append(node)
            for child in (getattr(node, "children", None) or []):
                walk(child)

        walk(scene)
        return bool(found)

    def test_the_player_title_does_not_blank_the_click_title(self):
        self.browser._start(audio=False, title="Clicked Movie")
        self.browser.load.on_load_start({})
        self.assertEqual((self.browser.load.starting or {}).get("title"),
                         "Clicked Movie")

    def test_a_load_in_flight_says_so(self):
        """The window used to go blank for the whole load — up to
        playback_timeout — with nothing distinguishing it from a failure."""
        self.browser.load.on_load_start({"title": "Some Movie"})
        self._slow()
        text = self._text()
        self.assertTrue(any("Loading" in t for t in text), text)
        self.assertIn("Some Movie", text)

    def test_a_failure_shows_the_reason_and_the_retries(self):
        self.browser.load.on_load_error({"title": "Some Movie",
                                    "detail": "tls: Error decoding",
                                    "timed_out": False, "can_transcode": True})
        text = self._text()
        self.assertTrue(any("Could not play" in t for t in text), text)
        self.assertTrue(any("tls: Error decoding" in t for t in text),
                        "the cause mpv logged never reached the user")
        self.assertTrue(any("Retry" == t for t in text), text)
        self.assertTrue(any("Transcode" in t for t in text), text)

    def test_a_timeout_is_labelled_as_one(self):
        self.browser.load.on_load_error({"title": "X", "timed_out": True,
                                    "can_transcode": True})
        self.assertTrue(any("Timed out" in t for t in self._text()))

    def test_no_transcode_retry_when_already_transcoding(self):
        """Re-requesting the same transcode would fail the same way."""
        self.browser.load.on_load_error({"title": "X", "timed_out": False,
                                    "can_transcode": False})
        self.assertFalse(any("Transcode" in t for t in self._text()))

    def test_retry_asks_the_player_and_shows_loading_again(self):
        self.browser.load.on_load_error({"title": "X", "timed_out": False,
                                    "can_transcode": True})
        self.browser.load.retry(False)
        self.assertEqual(self.controller.retries, [False])
        self.assertIsNone(self.browser.load.error)
        self.assertIsNotNone(self.browser.load.starting,
                             "the error stayed up, so the button reads dead")

    def test_transcode_retry_passes_the_flag(self):
        self.browser.load.on_load_error({"title": "X", "timed_out": False,
                                    "can_transcode": True})
        self.browser.load.retry(True)
        self.assertEqual(self.controller.retries, [True])

    def test_cancel_returns_to_browsing(self):
        self.browser.load.on_load_error({"title": "X", "timed_out": False,
                                    "can_transcode": True})
        self.browser.load.cancel_failed()
        self.assertIsNone(self.browser.load.error)
        self.assertTrue(self.browser._browsing)

    def test_playback_starting_clears_the_loading_screen(self):
        self.browser.load.on_load_start({"title": "Some Movie"})
        self.browser.on_playstate({"stopped": False, "is_audio": False,
                                   "id": "m1", "title": "Some Movie",
                                   "position": 1, "duration": 100})
        self.assertIsNone(self.browser.load.starting)

    def test_the_stop_on_the_failure_path_does_not_bounce_to_the_library(self):
        """The regression that made a failed load look like an unexplained
        bounce back to the library: _play_media's failure path calls stop(),
        whose stopped playstate used to return the browser to browse and
        wipe the error before it was ever seen."""
        self.browser.load.on_load_error({"title": "X", "detail": "tls",
                                    "timed_out": True, "can_transcode": True})
        self.browser.on_playstate({"stopped": True})
        self.assertIsNotNone(self.browser.load.error,
                             "the error was erased by the failure's own stop")
        self.assertFalse(self.browser._browsing,
                         "the user was bounced back to the library")

    def test_a_video_failure_stays_a_knockout_even_after_returning_to_browse(self):
        """Ordering-independent: window ownership is latched when the load
        starts, not re-read when the error lands."""
        self.browser.load.on_load_start({"title": "Movie"})
        self.browser._browsing = True          # as stop() would leave it
        self.browser.load.on_load_error({"title": "Movie", "timed_out": True,
                                    "can_transcode": True})
        self.assertIsNotNone(self.browser.load.error,
                             "a video failure was downgraded to a toast")

    def test_cancel_stops_the_load_and_returns_to_browsing(self):
        self.browser.load.on_load_start({"title": "Movie"})
        self.browser.load.cancel_loading()
        self.assertTrue(self.controller.cancelled,
                        "the player was never told to abandon the load")
        self.assertIsNone(self.browser.load.starting)
        self.assertTrue(self.browser._browsing)

    def test_the_loading_screen_offers_a_cancel(self):
        self.browser.load.on_load_start({"title": "Movie"})
        self._slow()
        self.assertIn("Cancel", self._text())

    def test_a_stop_does_not_erase_the_error(self):
        """A failed load calls stop() on its way out. Clearing on any stopped
        playstate would wipe the error before its first frame."""
        self.browser.load.on_load_error({"title": "X", "timed_out": False,
                                    "can_transcode": True})
        self.browser.on_playstate({"stopped": True})
        self.assertIsNotNone(self.browser.load.error)


if __name__ == "__main__":
    unittest.main()
