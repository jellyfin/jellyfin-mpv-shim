"""PlayerManager state-machine / race tests, backed by :class:`FakeMPV`.

No real mpv, server, or window: the fake backend lets us fire the eof / abort /
shutdown callbacks that ``PlayerManager`` reacts to, on arbitrary threads and in
adversarial orders, and drive the queued-task drain (normally pumped by the
action thread) by hand.

Each test names the audit-era race it guards against. The central invariants
under test are the *playback epoch* (`_play_epoch`) and the *finished dedup
lock* (`_finished_lock`) that together decide whether an end-of-playback
callback is allowed to advance the queue.
"""

import sys
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, __import__("os").path.dirname(__file__))
# ...and the repo root. Run as a script -- which the __main__ block at the
# bottom invites -- `sys.path[0]` is this directory and the root is on the
# path nowhere, so `jellyfin_mpv_shim` resolves to whatever is pip-installed:
# silently, and it *runs*, against the previous release. Measured once as a
# renderer.lua from a fortnight ago failing a test about this tree.
# run_integration.py is unaffected (it spawns -m unittest with cwd=root).
sys.path.insert(0, __import__("os").path.dirname(__import__("os").path.dirname(
    __import__("os").path.dirname(__import__("os").path.abspath(__file__)))))
import _harness as h  # noqa: E402


player_module = h.import_player_with_fake_mpv()


class FakeParent:
    def __init__(self, has_next=False, next_video=None):
        self.has_next = has_next
        self.has_prev = False
        self._next_video = next_video
        self.is_local = False
        self.queue = []

    def get_next(self):
        return FakeMediaItem(self._next_video)


class FakeMediaItem:
    def __init__(self, video):
        self.video = video


class FakeVideo:
    def __init__(self, item_id="v", duration=100, has_next=False, next_video=None,
                 client="client"):
        self.item_id = item_id
        self._duration = duration
        self.parent = FakeParent(has_next, next_video)
        self.client = client
        self.is_transcode = False
        self.aid = None
        self.sid = None
        self.media_source = {"Id": "ms"}
        self.playback_info = {"PlaySessionId": "ps"}
        self.played = []          # records set_played calls
        self.terminated = False

    def get_duration(self):
        return self._duration

    def get_playlist_id(self):
        return "pl-%s" % self.item_id

    def set_played(self, value=True):
        self.played.append(value)

    def terminate_transcode(self):
        self.terminated = True

    def stream_release(self):
        return self.terminate_transcode


class RecordingClient:
    """Jellyfin client stand-in that records the stop payload, so tests can
    assert *what position* an item was reported stopped at (mid-file vs. full
    duration)."""

    def __init__(self):
        self.jellyfin = self
        self.stops = []

    def session_stop(self, options):
        self.stops.append(options)

    def session_progress(self, options):
        pass

    def session_playing(self, options):
        pass


class RaisingMPV(h.fake_mpv_class()):
    """FakeMPV that raises a chosen 'mpv is gone' error when a named property is
    *read*. The base FakeMPV can only raise from command(); this models an mpv
    that died under a property access (the #458/#503 close-crash path), which is
    what send_timeline / the observers actually hit."""

    def __init__(self, raise_prop=None, raise_exc=None, **kw):
        object.__setattr__(self, "_raise_prop", raise_prop)
        object.__setattr__(self, "_raise_exc", raise_exc)
        super().__init__(**kw)

    def __getattribute__(self, name):
        d = object.__getattribute__(self, "__dict__")
        if d.get("_raise_prop") == name:
            raise d.get("_raise_exc")
        return object.__getattribute__(self, name)


def _stub_advance(pm):
    """Replace the collaborators finished_callback fans out to with recorders so
    the *decision* (advance vs stop vs skip) is observable without dragging in
    real play() / timeline plumbing."""
    calls = {"play": [], "stopped": []}
    pm.play = lambda video, *a, **k: calls["play"].append(video)
    pm.send_timeline_stopped = lambda *a, **k: calls["stopped"].append((a, k))
    return calls


class FinishedCallbackTest(unittest.TestCase):
    def _player(self, **video_kw):
        pm = h.build_player(player_module, test=self)
        pm._video = FakeVideo(**video_kw)
        return pm

    def test_eof_auto_advances_to_next(self):
        # Genuine EOF with a next item + auto_play → advance to the next video.
        nxt = FakeVideo(item_id="next")
        pm = self._player(has_next=True, next_video=nxt)
        pm._reached_eof = True
        calls = _stub_advance(pm)

        with mock.patch.object(player_module.settings, "auto_play", True), \
                mock.patch.object(player_module.settings, "force_set_played", True):
            pm._queue_finished()
            pm.update()  # action-thread drain

        self.assertEqual(calls["play"], [nxt])
        # The finished item was at a real EOF, so force_set_played marks it.
        self.assertEqual(pm._video.played if pm._video is nxt else None, None)

    def test_cast_landing_at_eof_does_not_skip_the_cast_item(self):
        # AUDIT RACE (cast-at-eof epoch): an EOF fires and queues a finished
        # callback; in the same instant a cast/play swaps in a new item and
        # bumps the epoch. The stale callback must NOT run — otherwise it marks
        # the just-cast item played and auto-advances past it.
        pm = self._player(has_next=True, next_video=FakeVideo(item_id="next"))
        pm._reached_eof = True
        calls = _stub_advance(pm)

        with mock.patch.object(player_module.settings, "auto_play", True), \
                mock.patch.object(player_module.settings, "force_set_played", True):
            pm._queue_finished()  # queued under epoch 0

            # A new item is cast: replicate the epoch bump + lock release that
            # _play_media performs when a fresh file becomes current.
            cast_video = FakeVideo(item_id="cast")
            pm._play_epoch += 1
            if pm._finished_lock.locked():
                pm._finished_lock.release()
            pm._video = cast_video
            pm._reached_eof = False

            pm.update()  # drain the now-stale callback

        self.assertEqual(calls["play"], [], "stale callback advanced the queue")
        self.assertEqual(cast_video.played, [], "just-cast item wrongly marked played")

    def test_abort_far_from_end_not_marked_watched(self):
        # AUDIT RACE (abort vs eof): playback-abort fires on decode/network
        # failure too, not just a clean finish. An abort far from the end must
        # not be recorded as watched.
        pm = self._player(has_next=False, duration=100)
        pm._reached_eof = False
        pm._last_playback_position = 12  # nowhere near the 100s end
        calls = _stub_advance(pm)
        # finished_callback clears _video at the end of a queue (so the app
        # stops looking active), so hold our own reference.
        video = pm._video

        with mock.patch.object(player_module.settings, "force_set_played", True), \
                mock.patch.object(player_module.settings, "auto_play", True):
            pm.finished_callback(True, pm._play_epoch)

        self.assertEqual(video.played, [])
        self.assertEqual(calls["play"], [])

    def test_a_stream_that_failed_to_its_end_in_a_queue_is_not_a_finish(self):
        """#783: an HLS stream whose segments all fail runs to the end of its
        playlist, and with a next item queued mpv fires eof-reached -- which
        _finished_at_eof takes alone as a finish. Far from the end on a
        streaming client it is an interruption: no watched mark, no advance
        (Izzie, 2026-09-28)."""
        pm = self._player(has_next=True, duration=100)
        pm._reached_eof = True
        pm._last_playback_position = 12
        pm._video.client = object()         # streamed, not a local file
        player_module.clear_mpv_errors()
        # What mpv 0.40 logs when every remaining HLS segment fails.
        player_module.mpv_log_handler(
            "warn", "ffmpeg/demuxer", "hls: Failed to open segment 2 of "
            "playlist 0\n")
        calls = _stub_advance(pm)
        video = pm._video
        with mock.patch.object(player_module.settings, "force_set_played", True), \
                mock.patch.object(player_module.settings, "auto_play", True):
            pm.finished_callback(True, pm._play_epoch)
        self.assertEqual(video.played, [], "a failed stream marked watched")
        self.assertEqual(calls["play"], [], "a failed stream advanced")

    def test_a_short_end_with_no_stream_failure_is_a_finish(self):
        """Item 9 (Izzie, 2026-09-28): the #783 check stops only a stream
        mpv saw fail. A file genuinely shorter than the server's runtime --
        a VBR MP3 with no length header, a recording cut short -- ends
        cleanly at its real end, far from the metadata's, with no network
        failure logged: that is a finish, marked watched, and the queue
        advances. What those files do log must not count either."""
        nxt = FakeVideo(item_id="next")
        pm = self._player(has_next=True, next_video=nxt, duration=512)
        pm._reached_eof = True
        pm._last_playback_position = 120
        pm._video.client = object()
        player_module.clear_mpv_errors()
        for level, prefix, text in (
                ("warn", "ffmpeg/demuxer",
                 "mp3: Estimating duration from bitrate, this may be "
                 "inaccurate"),
                ("warn", "mkv", "mkv metadata beyond end of file - "
                 "incomplete file?"),
                ("error", "ffmpeg/video",
                 "h264: corrupted macroblock 15 9 (total_coeff=-1)")):
            player_module.mpv_log_handler(level, prefix, text)
        calls = _stub_advance(pm)
        video = pm._video
        with mock.patch.object(player_module.settings, "force_set_played", True), \
                mock.patch.object(player_module.settings, "auto_play", True):
            pm.finished_callback(True, pm._play_epoch)
        pm._reporter.drain(5.0)   # the mark is queued (queue_played_mark)
        self.assertEqual(video.played, [True], "a genuine end read as a failure")
        self.assertEqual(calls["play"], [nxt], "the queue did not advance")

    def test_a_previous_files_stream_failure_does_not_carry_over(self):
        """The record belongs to one file: clear_mpv_errors at load start
        (`_play_media`) drops it, so the next item's clean short end is a
        finish."""
        pm = self._player(has_next=False, duration=512)
        pm._reached_eof = True
        pm._last_playback_position = 120
        pm._video.client = object()
        player_module.mpv_log_handler(
            "error", "curl", "transfer failed: Server returned nothing "
            "(no headers, no data)")
        player_module.clear_mpv_errors()
        _stub_advance(pm)
        video = pm._video
        with mock.patch.object(player_module.settings, "force_set_played", True):
            pm.finished_callback(True, pm._play_epoch)
        pm._reporter.drain(5.0)   # the mark is queued (queue_played_mark)
        self.assertEqual(video.played, [True])

    def test_a_seek_into_the_last_seconds_is_still_a_finish(self):
        """The #783 check must not misread a skip to the credits: a seek into
        the last seconds that reaches EOF before the next 5 s progress tick
        left the last known position at its pre-seek value -- no advance,
        no watched mark. mpv's own clock (it keeps the file open at EOF in a
        queue) is the fresher reading."""
        nxt = FakeVideo(item_id="next")
        pm = self._player(has_next=True, next_video=nxt, duration=100)
        pm._reached_eof = True
        pm._last_playback_position = 12      # the last tick, before the seek
        pm._player.playback_time = 99        # where mpv actually is
        pm._video.client = object()
        calls = _stub_advance(pm)
        video = pm._video
        with mock.patch.object(player_module.settings, "force_set_played", True), \
                mock.patch.object(player_module.settings, "auto_play", True):
            pm.finished_callback(True, pm._play_epoch)
        pm._reporter.drain(5.0)   # the mark is queued (queue_played_mark)
        self.assertEqual(video.played, [True], "a finish read as a failure")
        self.assertEqual(calls["play"], [nxt], "the queue did not advance")

    def test_a_finished_seek_records_where_it_landed(self):
        """So the check above has something fresher than the last tick when
        the file is not held open (the last item of a queue)."""
        pm = self._player(duration=100)
        pm._last_playback_position = 12
        pm._player.playback_time = 97
        pm._on_seeking("seeking", False)
        self.assertEqual(pm._last_playback_position, 97)

    def test_eof_at_end_is_marked_watched(self):
        # Positive control for the above: a genuine EOF is recorded watched.
        pm = self._player(has_next=False, duration=100)
        pm._reached_eof = True
        _stub_advance(pm)
        video = pm._video
        with mock.patch.object(player_module.settings, "force_set_played", True):
            pm.finished_callback(True, pm._play_epoch)
        pm._reporter.drain(5.0)   # the mark is queued (queue_played_mark)
        self.assertEqual(video.played, [True])

    def test_video_nulled_mid_callback_is_survived(self):
        # AUDIT RACE (_video snapshot): another thread (stop / mpv disconnect)
        # can null self._video even while we hold _lock. finished_callback must
        # snapshot and bail, not crash.
        pm = self._player()
        pm._video = None
        pm.pause_ignore = True
        # Must not raise, and must clear pause_ignore.
        pm.finished_callback(True, pm._play_epoch)
        self.assertFalse(pm.pause_ignore)

    def test_only_one_of_racing_finish_observers_advances(self):
        # AUDIT RACE (eof + abort both fire): the eof and abort observers can
        # both call _queue_finished. Only the one that wins the non-blocking
        # _finished_lock (has_lock=True) may advance; the loser no-ops.
        pm = self._player(has_next=True, next_video=FakeVideo(item_id="next"))
        pm._reached_eof = True
        calls = _stub_advance(pm)

        barrier = h.spin_barrier(2)

        def observer():
            barrier.wait()
            pm._queue_finished()

        with mock.patch.object(player_module.settings, "auto_play", True), \
                mock.patch.object(player_module.settings, "force_set_played", False):
            h.run_concurrently(observer, 2)
            # Two tasks are queued (one with the lock, one without). Drain both.
            pm.update()

        # Exactly one advance, regardless of which observer won the lock.
        self.assertEqual(len(calls["play"]), 1)


class UpdateDrainTest(unittest.TestCase):
    def test_update_runs_all_queued_tasks_and_survives_exceptions(self):
        # INVARIANT (action-thread survival): update() pumps the task queue and
        # a single failing task must not abort the drain or kill the pump —
        # otherwise every later stop/next/menu action is silently dropped.
        pm = h.build_player(player_module, test=self)
        ran = []

        def ok(tag):
            ran.append(tag)

        def boom():
            raise RuntimeError("task blew up")

        pm.put_task(ok, "a")
        pm.put_task(boom)
        pm.put_task(ok, "b")
        pm.update()
        self.assertEqual(ran, ["a", "b"])
        self.assertTrue(pm.evt_queue.empty())

    def test_mpv_disconnect_error_in_task_is_handled_not_raised(self):
        # A task hitting a dead mpv raises a _mpv_errors member; update() must
        # route it to _handle_mpv_disconnect, not let it escape the drain.
        pm = h.build_player(player_module, test=self)
        handled = []
        pm._handle_mpv_disconnect = lambda: handled.append(True)

        def dead():
            raise BrokenPipeError()

        pm.put_task(dead)
        pm.update()
        self.assertEqual(handled, [True])


class ShutdownTeardownTest(unittest.TestCase):
    def test_shutdown_task_nulls_video_and_runs_stop_cmd(self):
        # The mpv "shutdown" event only flips a flag + queues _handle_mpv_shutdown
        # onto the action thread; the queued task does the _video swap (under
        # _lock, serialized against stop/play) and the offline stop report.
        pm = h.build_player(player_module, test=self)
        pm._video = FakeVideo(item_id="v", client=None)
        # Announced, as every start path does: stop_cmd is owed only for a
        # playback that play_cmd announced (StopCmdPairTest).
        pm.playback_started()
        reports = []
        pm._report_stopped_offline = lambda video: reports.append(video)
        stop_cmds = []

        with mock.patch.object(player_module.PlayerManager, "exec_stop_cmd",
                               staticmethod(lambda: stop_cmds.append(True))):
            # Run the queued teardown task as the action thread would.
            pm.put_task(pm._handle_mpv_shutdown)
            pm.update()

        self.assertIsNone(pm._video)
        # The offline stop report is spawned on a daemon thread; give it a beat.
        for _ in range(50):
            if reports:
                break
            threading.Event().wait(0.01)
        self.assertEqual(len(reports), 1)
        self.assertEqual(stop_cmds, [True])

    def test_shutdown_task_drains_even_when_mpv_already_dead(self):
        # INVARIANT: the shutdown teardown must run even after _mpv_alive is
        # False — update() drains the queue before it ever touches the player.
        pm = h.build_player(player_module, test=self)
        pm._mpv_alive = False
        pm._video = FakeVideo(item_id="v", client=None)
        pm._report_stopped_offline = lambda video: None
        ran = []
        pm.put_task(lambda: ran.append(True))
        pm.update()
        self.assertEqual(ran, [True])


class StopCmdPairTest(unittest.TestCase):
    """stop_cmd is play_cmd's pair: it runs once whenever a playback that
    play_cmd announced ends, whatever the reason, and never when nothing was
    playing. Owner, 2026-10-17: "it should run once when playback ends no
    matter the reason. It was built for stuff like home assistant
    integration/lighting/suppressing screen lock/etc". A queue end and a lost
    connection used to run it zero times and twice respectively, and a Stop
    with nothing playing ran it anyway."""

    def setUp(self):
        self.stop_cmds = []
        p = mock.patch.object(player_module.PlayerManager, "exec_stop_cmd",
                              staticmethod(lambda: self.stop_cmds.append(1)))
        p.start()
        self.addCleanup(p.stop)
        self.pm = pm = h.build_player(player_module, test=self)
        pm.push_playstate = lambda stopped=False: None
        pm.send_timeline_stopped = lambda *a, **k: None
        pm.get_timeline_options = lambda *a, **k: {"PositionTicks": 0}
        pm._report_stopped_offline = lambda video: None
        pm.release_stream = lambda video: None

    def play(self, item_id="v"):
        """What every start path does around play(): the video is set, then
        the start is announced."""
        self.pm._video = FakeVideo(item_id=item_id)
        self.pm._player.playback_abort = False
        self.pm.playback_started()

    def drain(self):
        self.pm.update()
        t = self.pm._terminate_thread
        if t is not None:
            t.join(5)

    def test_a_stop_runs_it_once_per_playback(self):
        for n in range(1, 4):
            self.play()
            self.pm.stop()
            self.assertEqual(len(self.stop_cmds), n)

    def test_a_stop_with_nothing_playing_does_not(self):
        for _ in range(3):
            self.pm.stop()
        self.assertEqual(self.stop_cmds, [])

    def test_the_queue_ending_runs_it(self):
        for n in range(1, 4):
            self.play()
            self.pm.finished_callback(True, self.pm._play_epoch)
            self.assertEqual(len(self.stop_cmds), n)

    def test_a_window_close_runs_it_once(self):
        self.play()
        self.pm._on_shutdown_event(None)
        self.pm._on_shutdown_event(None)     # the socket closing, after
        self.drain()
        self.assertEqual(len(self.stop_cmds), 1)

    def test_a_lost_connection_runs_it_once(self):
        self.play()
        handle = self.pm._player
        self.pm._handle_mpv_disconnect()
        self.drain()
        # Our own terminate closing mpv must not then read as mpv shutting
        # down: no second teardown, no second hook.
        self.pm._on_shutdown_event(None)
        self.pm._on_ipc_closed(handle)
        self.drain()
        self.assertEqual(len(self.stop_cmds), 1)

    def test_a_start_over_playback_hands_over_by_default(self):
        """Owner, 2026-10-17: "hand over by default, make the pair
        configurable". Measured first: a start over current playback never
        called stop(), so this is unchanged behaviour."""
        self.play("a")
        self.pm.playback_starting()
        self.play("b")
        self.assertEqual(self.stop_cmds, [])
        self.pm.stop()
        self.assertEqual(len(self.stop_cmds), 1)

    def test_a_start_over_playback_can_end_it_first(self):
        with mock.patch.object(player_module.settings,
                               "stop_cmd_on_replace", True):
            self.play("a")
            self.pm.playback_starting()
            self.assertEqual(len(self.stop_cmds), 1)
            self.play("b")
            self.pm.stop()
        self.assertEqual(len(self.stop_cmds), 2)

    def test_app_exit_runs_it_once(self):
        self.play()
        self.pm._save_window_geometry = lambda: None
        handle = self.pm._player
        with mock.patch.object(player_module, "is_using_ext_mpv", True):
            self.pm.terminate()
        self.pm._on_shutdown_event(None)
        self.pm._on_ipc_closed(handle)
        self.drain()
        self.assertEqual(len(self.stop_cmds), 1)


class OwnCloseIsNotAnOutsideShutdownTest(unittest.TestCase):
    """When the app closes mpv itself, mpv's shutdown (or its socket
    closing) must not run the outside-shutdown path: that started a second
    terminate thread and the shutdown teardown (review finding F5)."""

    def test_our_terminate_marks_the_handle(self):
        pm = h.build_player(player_module, test=self)
        handle = pm._player
        pm._terminate_mpv(handle)
        pm._terminate_thread = None
        pm._on_shutdown_event(None)
        self.assertTrue(pm.evt_queue.empty(),
                        "our own terminate queued the shutdown teardown")
        self.assertIsNone(pm._terminate_thread,
                          "our own terminate started a second terminate")

    def test_an_outside_shutdown_still_tears_down(self):
        """Positive control."""
        pm = h.build_player(player_module, test=self)
        pm._terminate_mpv = lambda player=None: None
        pm._on_shutdown_event(None)
        self.assertFalse(pm.evt_queue.empty())


class TeardownDoesNotHoldTheWindowTest(unittest.TestCase):
    """The browser must get its window back before the server teardown runs.

    ``stop()`` runs inline on the browser's loop thread whenever the player's
    lock is free (run_action's fast path), and ``finished_callback`` is what
    the browser waits on at the end of a queue. Freeing the stream is a
    blocking round trip that hangs for the whole socket timeout against a
    server that accepts connections and never answers — which is where these
    tests put it.
    """

    class BlockingVideo(FakeVideo):
        def __init__(self, **kw):
            super().__init__(**kw)
            self.released = threading.Event()
            self.may_return = threading.Event()

        def terminate_transcode(self):
            self.released.set()
            # An unreachable server, modelled: never answers on its own.
            self.may_return.wait(5)
            self.terminated = True

    def _player(self, video):
        pm = h.build_player(player_module, test=self)
        pm._mpv_alive = True
        # Something is playing: stop() early-returns on an aborted player,
        # which is the FakeMPV's idle default.
        pm._player.playback_abort = False
        pm._video = video
        pm.pushed = []
        pm.push_playstate = lambda stopped=False: pm.pushed.append(stopped)
        pm.send_timeline_stopped = lambda *a, **k: None
        pm.get_timeline_options = lambda *a, **k: {"PositionTicks": 0}
        return pm

    def _drain(self, pm, video):
        video.may_return.set()
        pm._reporter.drain(5.0)

    def test_stop_returns_without_waiting_for_the_release(self):
        video = self.BlockingVideo()
        pm = self._player(video)
        with mock.patch.object(player_module.PlayerManager, "exec_stop_cmd",
                               staticmethod(lambda: None)):
            pm.stop()
        # set_paused pushes one of its own on the way past, so it is the last
        # word that matters here.
        self.assertEqual(pm.pushed[-1:], [True],
                         "the browser was not told playback stopped")
        self.assertTrue(video.released.wait(5), "the release never ran")
        self.assertFalse(video.terminated,
                         "stop() waited for the release to come back")
        self._drain(pm, video)
        self.assertTrue(video.terminated)

    def test_end_of_queue_returns_without_waiting_for_the_release(self):
        video = self.BlockingVideo()
        pm = self._player(video)
        pm.finished_callback(True, pm._play_epoch)
        self.assertEqual(pm.pushed, [True])
        self.assertTrue(video.released.wait(5))
        self.assertFalse(video.terminated)
        self._drain(pm, video)
        self.assertTrue(video.terminated)


class BackendMatrixTest(unittest.TestCase):
    """Assertions that must hold identically on both mpv backends. Run once per
    backend by run_integration.py (JMS_TEST_BACKEND); the divergence is in which
    exception type means 'mpv is gone'."""

    def test_mpv_errors_tuple_matches_active_backend(self):
        errs = player_module._mpv_errors
        self.assertIn(BrokenPipeError, errs)   # shared by both backends
        if h.BACKEND == "libmpv":
            self.assertFalse(player_module.is_using_ext_mpv)
            self.assertIn(player_module.mpv.ShutdownError, errs)
        else:
            self.assertTrue(player_module.is_using_ext_mpv)
            self.assertIn(TimeoutError, errs)

    def test_backend_specific_disconnect_error_in_task_is_handled(self):
        # The disconnect guard must catch the backend's *divergent* error member
        # (ShutdownError on libmpv, TimeoutError on jsonipc), not only the shared
        # BrokenPipeError — a guard that caught one but not the other was an
        # audit-era, backend-specific bug.
        pm = h.build_player(player_module, test=self)
        handled = []
        pm._handle_mpv_disconnect = lambda: handled.append(True)
        err = h.backend_disconnect_error(player_module)

        def dead():
            raise err()

        pm.put_task(dead)
        pm.update()
        self.assertEqual(handled, [True],
                         "%s not caught by _mpv_errors on backend %s"
                         % (err.__name__, h.BACKEND))


class CloseCrashHangTest(unittest.TestCase):
    """Issue #458: closing mpv mid-playback crashed / hung the worker. A
    disconnect (ShutdownError on libmpv, BrokenPipeError on both) firing during
    the action-thread ``update()`` drain *or* during a timeline send must be
    caught, the worker must survive and keep draining, teardown must run, and
    the item torn down mid-file must NOT be reported at full duration or marked
    watched."""

    def _wait_for(self, predicate, timeout=1.0):
        # Bounded, deterministic wait: _handle_mpv_disconnect reports the stop
        # on a daemon thread. Poll rather than sleep-a-fixed-amount, so this
        # returns the instant the report lands (and fails fast if it never does).
        tick = threading.Event()
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if predicate():
                return True
            tick.wait(0.005)
        return predicate()

    def _mid_file_video(self):
        client = RecordingClient()
        video = FakeVideo(item_id="v", duration=100, client=client)
        return video, client

    def test_close_mid_update_survives_and_reports_mid_file(self):
        # A queued task hits a dead mpv (BrokenPipeError) mid-drain. update()
        # must route it to the real _handle_mpv_disconnect (not crash), keep
        # draining later tasks, null the video, and report the stop at the last
        # known position — never at full duration, never marked watched.
        video, client = self._mid_file_video()
        pm = h.build_player(player_module, video=video, test=self)
        pm.last_seek = 12.0        # mid-file
        pm.start_time = 1.0
        ran_after = []

        def dead():
            raise BrokenPipeError()

        pm.put_task(dead)
        pm.put_task(lambda: ran_after.append(True))  # proves the drain continued
        pm.update()

        self.assertEqual(ran_after, [True], "drain aborted after the disconnect")
        self.assertIsNone(pm._video, "video not cleared on disconnect")
        self.assertFalse(pm._mpv_alive)
        self.assertTrue(self._wait_for(lambda: bool(client.stops)),
                        "stop was never reported after mid-file close")
        reported = client.stops[-1]["PositionTicks"]
        self.assertEqual(reported, int(12.0 * 10000000),
                         "mid-file close reported at the wrong position")
        self.assertNotEqual(reported, int(100 * 10000000),
                            "mid-file close wrongly reported at full duration")
        self.assertEqual(video.played, [], "mid-file close wrongly marked watched")

    def test_close_mid_update_backend_divergent_error_survives(self):
        # The same, but with the backend's *divergent* disconnect member
        # (ShutdownError on libmpv, TimeoutError on jsonipc) — the #458 crash
        # class was backend-specific, so both must be caught mid-drain.
        video, client = self._mid_file_video()
        pm = h.build_player(player_module, video=video, test=self)
        pm.last_seek = 5.0
        pm.start_time = 1.0
        err = h.backend_disconnect_error(player_module)
        ran_after = []

        def dead():
            raise err()

        pm.put_task(dead)
        pm.put_task(lambda: ran_after.append(True))
        pm.update()

        self.assertEqual(ran_after, [True],
                         "%s aborted the drain on backend %s"
                         % (err.__name__, h.BACKEND))
        self.assertIsNone(pm._video)
        self.assertTrue(self._wait_for(lambda: bool(client.stops)))
        self.assertEqual(video.played, [])

    def test_close_mid_send_timeline_survives_and_not_watched(self):
        # A property read dies mid send_timeline() (the timeline-thread path).
        # _mpv_errors must catch it, the worker survives, the video is torn
        # down, and it is reported at its mid-file position, not marked watched.
        video, client = self._mid_file_video()
        pm = h.build_player(player_module, video=video, test=self)
        pm._player = RaisingMPV(raise_prop="playback_abort",
                                raise_exc=BrokenPipeError())
        pm.should_send_timeline = True
        pm.last_seek = 33.0
        pm.start_time = 1.0

        # run in a worker so run_concurrently re-raises anything that escapes —
        # a clean return proves send_timeline swallowed the disconnect itself.
        h.run_concurrently(pm.send_timeline, 1)

        self.assertIsNone(pm._video)
        self.assertFalse(pm._mpv_alive)
        self.assertTrue(self._wait_for(lambda: bool(client.stops)))
        self.assertEqual(client.stops[-1]["PositionTicks"], int(33.0 * 10000000))
        self.assertEqual(video.played, [])


@unittest.skipUnless(h.BACKEND == "jsonipc",
                     "#503 is the external-mpv broken-pipe path")
class ExternalBrokenPipeTest(unittest.TestCase):
    """Issue #503: external mpv drops its IPC pipe (BrokenPipeError) on a
    property read during send_timeline. _mpv_errors must catch it and the
    timeline worker must keep running rather than dying on the escape."""

    def test_broken_pipe_in_send_timeline_keeps_worker_running(self):
        client = RecordingClient()
        video = FakeVideo(item_id="v", duration=100, client=client)
        pm = h.build_player(player_module, video=video, test=self)
        pm._player = RaisingMPV(raise_prop="playback_abort",
                                raise_exc=BrokenPipeError())
        pm.should_send_timeline = True
        pm.last_seek = 7.0
        pm.start_time = 1.0

        # First send hits the broken pipe; must not raise out of the worker.
        h.run_concurrently(pm.send_timeline, 1)
        self.assertFalse(pm._mpv_alive)

        # The worker is still alive: a subsequent tick runs cleanly (video is
        # gone / should_send_timeline cleared, so it early-returns) rather than
        # throwing a second time.
        h.run_concurrently(pm.send_timeline, 1)


class ResumeAtEofTest(unittest.TestCase):
    """Issues #157 / #323: mpv resuming a file at (or past) its end must not be
    mistaken for a genuine finish (which produced endless episode skipping,
    especially with auto shader profiles reloading the file). #323 was
    external-only, so running this on both backends is the parity check."""

    def _player(self, **video_kw):
        pm = h.build_player(player_module, test=self)
        pm._video = FakeVideo(**video_kw)
        return pm

    def test_builtin_resume_playback_disabled(self):
        # a5731db (#323): mpv's own watch-later resume is turned off at init so
        # it can't seek a fresh file to a saved end position under us.
        self.assertIs(player_module.playerManager._player.resume_playback, False)

    def test_resume_at_end_not_marked_watched(self):
        # The live player sits at the very end (a resume position), but no
        # genuine eof was observed and no timeline tick recorded a position.
        # _finished_at_eof keys off _reached_eof / _last_playback_position, not
        # the live player time, so this is NOT counted as watched.
        pm = self._player(has_next=False, duration=100)
        pm._reached_eof = False
        pm._last_playback_position = 0
        pm._player.playback_time = 100      # resume-at-EOF
        pm._player.duration = 100
        calls = _stub_advance(pm)
        video = pm._video

        with mock.patch.object(player_module.settings, "force_set_played", True), \
                mock.patch.object(player_module.settings, "auto_play", True):
            pm.finished_callback(True, pm._play_epoch)

        self.assertEqual(video.played, [],
                         "resume-at-end wrongly marked the item watched")
        self.assertEqual(calls["play"], [],
                         "resume-at-end wrongly auto-advanced")

    def test_stale_finished_from_reload_discarded_by_epoch(self):
        # An auto-profile / shader reload re-loads the same file: the eof from
        # the prior load queued a finished callback under the old epoch, then
        # the reload bumps the epoch and resets _reached_eof (as _play_media
        # does). The stale callback must be discarded — not advance, not mark
        # watched — even though the reloaded file may momentarily read at end.
        nxt = FakeVideo(item_id="next")
        pm = self._player(has_next=True, next_video=nxt, duration=100)
        pm._reached_eof = True
        calls = _stub_advance(pm)

        with mock.patch.object(player_module.settings, "auto_play", True), \
                mock.patch.object(player_module.settings, "force_set_played", True):
            pm._queue_finished()  # queued under epoch 0 (the pre-reload eof)

            # The reload makes the same file current again: epoch bump + eof
            # reset + lock release, exactly as _play_media does.
            pm._play_epoch += 1
            pm._reached_eof = False
            pm._last_playback_position = 0
            if pm._finished_lock.locked():
                pm._finished_lock.release()

            pm.update()  # drain the now-stale callback

        self.assertEqual(calls["play"], [],
                         "stale post-reload callback auto-advanced")
        self.assertEqual(pm._video.played, [],
                         "stale post-reload callback marked the item watched")


class WatchedSkipOrderTest(unittest.TestCase):
    """Regression: the 'mark watched' keybind marked the item played and THEN
    advanced — so the advance's final stop report (mid-episode position)
    landed after set_played and left partial progress on a watched item. The
    stop report must be sent before the played mark."""

    def test_stop_report_lands_before_set_played(self):
        nxt = FakeVideo(item_id="next")
        pm = h.build_player(player_module, test=self)
        video = FakeVideo(has_next=True, next_video=nxt)
        pm._video = video

        order = []
        pm.play = lambda v, *a, **k: order.append("play")
        pm.send_timeline_stopped = lambda *a, **k: order.append("stop_report")
        video.set_played = lambda value=True: order.append("set_played")

        pm.watched_skip()

        self.assertIn("set_played", order, "item never marked watched")
        self.assertIn("stop_report", order, "no final stop report sent")
        self.assertLess(order.index("stop_report"), order.index("set_played"),
                        "stop report after set_played overwrites watched "
                        "state with partial progress")
        self.assertIn("play", order, "did not advance to the next episode")

    def test_no_next_episode_still_marks_watched(self):
        pm = h.build_player(player_module, test=self)
        video = FakeVideo(has_next=False)
        pm._video = video
        pm.play = lambda *a, **k: None
        pm.send_timeline_stopped = lambda *a, **k: None

        pm.watched_skip()

        self.assertEqual(video.played, [True])

    def test_failed_advance_still_marks_watched(self):
        # The user's explicit mark must survive an advance failure (e.g. the
        # next item's playback-info request raising): set_played runs in a
        # finally, after whatever part of the stop report got out.
        pm = h.build_player(player_module, test=self)
        video = FakeVideo(has_next=True, next_video=FakeVideo(item_id="next"))
        pm._video = video

        def boom():
            raise RuntimeError("playback info failed")

        pm.play_next = boom

        with self.assertRaises(RuntimeError):
            pm.watched_skip()
        self.assertEqual(video.played, [True],
                         "advance failure dropped the explicit watched mark")


class EofPollRescueTest(unittest.TestCase):
    """Regression guard for LOST end-of-file notifications: the eof/abort
    observers ride the external-mpv IPC event pipeline that can drop
    property-change delivery (the field failure that made wait_property
    poll-assisted). update() must notice a parked-at-eof player and queue the
    finish itself."""

    def _player(self, **video_kw):
        import time as _time
        pm = h.build_player(player_module, test=self)
        pm._video = FakeVideo(**video_kw)
        pm.should_send_timeline = True
        pm.start_time = _time.time() - 30  # long past the just-advanced guard
        return pm

    def test_lost_eof_event_still_advances(self):
        nxt = FakeVideo(item_id="next")
        pm = self._player(has_next=True, next_video=nxt)
        calls = _stub_advance(pm)
        # mpv reached eof but the property-change event never arrived: the
        # attribute is set WITHOUT firing observers.
        pm._player.eof_reached = True

        with mock.patch.object(player_module.settings, "auto_play", True):
            pm.update()   # poll notices eof, queues finished_callback
            pm.update()   # drain runs it

        self.assertEqual(calls["play"], [nxt],
                         "lost eof event was not rescued; queue wedged")
        self.assertTrue(pm._reached_eof)

    def test_lost_abort_on_last_item_still_stops(self):
        pm = self._player(has_next=False)
        calls = _stub_advance(pm)
        # Last item: keep_open off, so mpv idles rather than reaching eof --
        # eof-reached stays False (its idle default) and playback-abort's
        # event was lost.
        pm._player.playback_abort = True

        pm.update()
        pm.update()

        self.assertTrue(calls["stopped"],
                        "lost playback-abort on the last item never reported "
                        "the finish")

    def test_no_rescue_right_after_an_advance(self):
        # A stale eof read in the first seconds after play() started the next
        # item must NOT re-finish it (start_time guard).
        import time as _time
        nxt = FakeVideo(item_id="next")
        pm = self._player(has_next=True, next_video=nxt)
        pm.start_time = _time.time()  # advance just began
        calls = _stub_advance(pm)
        pm._player.eof_reached = True

        pm.update()
        pm.update()

        self.assertEqual(calls["play"], [],
                         "poll rescue fired inside the just-advanced window")

    def test_no_rescue_while_timeline_stopped(self):
        # After a stop (or during an advance) should_send_timeline is False;
        # the poll must stay quiet.
        pm = self._player(has_next=False)
        pm.should_send_timeline = False
        calls = _stub_advance(pm)
        pm._player.playback_abort = True

        pm.update()
        pm.update()

        self.assertEqual(calls["stopped"], [])


if __name__ == "__main__":
    unittest.main()
