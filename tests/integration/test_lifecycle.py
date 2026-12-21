"""App / thread / process lifecycle tests.

Covers the three background daemons and the teardown paths that must stay
deterministic and non-hanging:

* ``ActionThread`` (action_thread.py) and ``TimelineManager`` (timeline.py) —
  each is a "must never die" loop pumped by a trigger Event. We start one, tick
  it, prove it survives an exception thrown by its stubbed collaborator, then
  ``stop()`` it and assert the join returns promptly and the thread is dead.
* ``PlayerManager.terminate()`` — stops playback, terminates the external mpv
  (only on the jsonipc backend), and stops trickplay.
* ``ClientManager.stop()`` — idempotent, and prompt even with an in-flight
  reconnect sleep parked on ``_stop_event`` (reuses the seams from
  test_clients_concurrency).
  and drops the dead child's command queue (the fork-echo / queue-leak fix).

Determinism: threads are driven by their trigger Events and woken by hand;
collaborators signal completion via ``threading.Event`` rather than sleeps.
"""

import os
import sys
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(__file__))
# ...and the repo root. Run as a script -- which the __main__ block at the
# bottom invites -- `sys.path[0]` is this directory and the root is on the
# path nowhere, so `jellyfin_mpv_shim` resolves to whatever is pip-installed:
# silently, and it *runs*, against the previous release. Measured once as a
# renderer.lua from a fortnight ago failing a test about this tree.
# run_integration.py is unaffected (it spawns -m unittest with cwd=root).
sys.path.insert(0, os.path.dirname(os.path.dirname(
    os.path.dirname(os.path.abspath(__file__)))))
import _harness as h  # noqa: E402


# player.py must be imported against the fake mpv *before* action_thread /
# timeline (which do ``from .player import playerManager``).
player = h.import_player_with_fake_mpv()

import jellyfin_mpv_shim.action_thread as action_thread  # noqa: E402
import jellyfin_mpv_shim.timeline as timeline            # noqa: E402


def _join_prompt(thread, stop_call, limit=3.0):
    """Invoke ``stop_call`` (which joins internally) and assert it returns well
    under ``limit`` seconds and the thread is dead."""
    start = time.monotonic()
    stop_call()
    elapsed = time.monotonic() - start
    return elapsed, thread.is_alive()


class ActionThreadLifecycleTest(unittest.TestCase):
    class FakePM:
        def __init__(self):
            self.updates = 0
            self.ticked = threading.Event()
            self.raise_once = False

        def is_active(self):
            return True

        def update(self):
            self.updates += 1
            self.ticked.set()
            if self.raise_once:
                self.raise_once = False
                raise RuntimeError("update blew up")

    def test_ticks_and_stops_promptly(self):
        fake = self.FakePM()
        t = action_thread.ActionThread()
        self.addCleanup(lambda: t.halt or t.stop())
        with mock.patch.object(action_thread, "playerManager", fake):
            t.start()
            # The loop ticks once immediately (is_active True).
            self.assertTrue(fake.ticked.wait(3), "action thread never ticked")
            elapsed, alive = _join_prompt(t, t.stop)
        self.assertLess(elapsed, 2.0, "stop() did not return promptly")
        self.assertFalse(alive, "action thread still alive after stop()")
        self.assertGreaterEqual(fake.updates, 1)

    def test_survives_exception_in_update(self):
        # A stubbed update() that raises must not kill the loop — the next tick
        # still runs. This pins the "must never die" guard.
        fake = self.FakePM()
        t = action_thread.ActionThread()
        self.addCleanup(lambda: t.halt or t.stop())
        with mock.patch.object(action_thread, "playerManager", fake):
            t.start()
            self.assertTrue(fake.ticked.wait(3))
            before = fake.updates
            fake.ticked.clear()
            fake.raise_once = True
            t.trigger.set()  # force another iteration
            self.assertTrue(fake.ticked.wait(3), "thread died on exception")
            self.assertTrue(t.is_alive())
            # And it keeps going after the raise.
            fake.ticked.clear()
            t.trigger.set()
            self.assertTrue(fake.ticked.wait(3))
            self.assertGreater(fake.updates, before + 1)
            elapsed, alive = _join_prompt(t, t.stop)
        self.assertLess(elapsed, 2.0)
        self.assertFalse(alive)

    def test_final_drain_runs_on_stop(self):
        # stop() sets halt and the loop exits, but the final drain must still
        # call update() once (shutdown-queued tasks depend on it).
        fake = self.FakePM()
        t = action_thread.ActionThread()
        self.addCleanup(lambda: t.halt or t.stop())
        with mock.patch.object(action_thread, "playerManager", fake):
            t.start()
            self.assertTrue(fake.ticked.wait(3))
            count_before_stop = fake.updates
            t.stop()
        # The final drain is an extra update() beyond whatever ticked while running.
        self.assertGreater(fake.updates, count_before_stop)
        self.assertFalse(t.is_alive())


class TimelineThreadLifecycleTest(unittest.TestCase):
    class FakePM:
        def __init__(self, raise_in_send=False):
            self.sent = 0
            self.ticked = threading.Event()
            self._raise_in_send = raise_in_send
            self.raise_once = False

        def is_active(self):
            return True

        def is_paused(self):
            return False

        def has_video(self):
            return True

        def send_timeline(self):
            self.sent += 1
            self.ticked.set()
            if self.raise_once:
                self.raise_once = False
                raise RuntimeError("send_timeline blew up")

    def test_ticks_and_stops_promptly(self):
        fake = self.FakePM()
        t = timeline.TimelineManager()
        self.addCleanup(lambda: t.halt or t.stop())
        with mock.patch.object(timeline, "playerManager", fake):
            t.start()
            self.assertTrue(fake.ticked.wait(3), "timeline thread never ticked")
            elapsed, alive = _join_prompt(t, t.stop)
        self.assertLess(elapsed, 2.0, "stop() did not return promptly")
        self.assertFalse(alive)
        self.assertGreaterEqual(fake.sent, 1)

    def test_survives_exception_in_send_timeline(self):
        # send_timeline() raising a bare Exception is caught by the run() guard
        # (the static send_timeline only swallows HTTPException / _mpv_errors),
        # so the thread must keep reporting.
        fake = self.FakePM()
        t = timeline.TimelineManager()
        self.addCleanup(lambda: t.halt or t.stop())
        with mock.patch.object(timeline, "playerManager", fake):
            t.start()
            self.assertTrue(fake.ticked.wait(3))
            before = fake.sent
            fake.ticked.clear()
            fake.raise_once = True
            t.trigger.set()
            self.assertTrue(fake.ticked.wait(3), "timeline thread died on exception")
            self.assertTrue(t.is_alive())
            fake.ticked.clear()
            t.trigger.set()
            self.assertTrue(fake.ticked.wait(3))
            self.assertGreater(fake.sent, before + 1)
            elapsed, alive = _join_prompt(t, t.stop)
        self.assertLess(elapsed, 2.0)
        self.assertFalse(alive)


class PlayerTerminateTest(unittest.TestCase):
    def test_terminate_stops_and_tears_down(self):
        pm = h.build_player(player, test=self)
        calls = {"stop": 0}
        # Isolate terminate()'s own contract: it must call stop(), stop trickplay,
        # and end mpv on both backends -- quit first, so scripts see
        # "shutdown" (#866).
        pm.stop = lambda: calls.__setitem__("stop", calls["stop"] + 1)
        trick_stopped = []
        pm.trickplay = mock.Mock()
        pm.trickplay.stop = lambda: trick_stopped.append(True)
        handle = pm._player

        pm.terminate()

        self.assertEqual(calls["stop"], 1, "terminate() did not call stop()")
        self.assertEqual(trick_stopped, [True], "trickplay was not stopped")
        self.assertTrue(handle.terminated, "mpv was not terminated")
        if not player.is_using_ext_mpv:
            self.assertTrue(handle.core_shutdown,
                            "libmpv terminated without being told to quit")

    def test_an_external_mpv_is_quit_only_when_the_app_started_it(self):
        """mpv_ext_start: false attaches to an mpv the user runs; quitting
        the app must leave it running (python-mpv-jsonipc's terminate then
        only drops the connection: it stops no process it did not start)."""
        if not player.is_using_ext_mpv:
            self.skipTest("external-mpv backend only")
        for started_by_us in (True, False):
            # Flipped in Settings since: it is about the next launch.
            for setting in (started_by_us, not started_by_us):
                with self.subTest(started_by_us=started_by_us,
                                  mpv_ext_start=setting), \
                        mock.patch.object(player.settings, "mpv_ext_start",
                                          setting):
                    pm = h.build_player(player, test=self)
                    pm.stop = lambda: None
                    pm.trickplay = None
                    handle = pm._player
                    if not started_by_us:
                        handle.__dict__["mpv_process"] = None
                    pm.terminate()
                    self.assertEqual(started_by_us,
                                     ("quit",) in handle.commands)


class ExitTakesMpvTest(unittest.TestCase):
    """After the exit's first step has quit mpv, the steps that follow
    (mpris, timeline, action thread, sync, clients, the browser) and any
    thread still running must not reach that mpv: on libmpv a command after
    terminate is a SIGSEGV. Plan §1b, .git/triage/2026-11-08-open-items-review-d."""

    def _exited(self, pm):
        """terminate() as main's first shutdown step runs it."""
        pm.stop = lambda: None
        pm.trickplay = None
        pm.terminate()

    def _assert_untouched(self, pm):
        # since() is a copy as of now: take it after everything has run.
        after = pm.journal.since("mpv.terminate")
        for kind in ("mpv.set", "mpv.cmd", "mpv.quit", "mpv.create"):
            after.never(kind, "mpv was reached after the exit quit it")

    def test_the_relay_blocked_across_the_teardown_cannot_reach_mpv(self):
        """C13: the browser's playstate relay is inside a handler that has
        already checked mpv is alive when the exit quits it."""
        from jellyfin_mpv_shim.serial_relay import SerialRelay

        pm = h.build_player(player, test=self)
        handle = pm._player
        entered, release = threading.Event(), threading.Event()

        class Blocking(type(handle)):
            def __setattr__(self, name, value):
                super().__setattr__(name, value)
                if name == "keepaspect" and not entered.is_set():
                    entered.set()
                    release.wait(5)

        handle.__class__ = Blocking
        relay = SerialRelay(lambda: pm.browse_yield(), "test-relay")
        self.addCleanup(relay.stop)
        self.addCleanup(release.set)
        relay()
        self.assertTrue(entered.wait(5), "the relay never reached mpv")

        self._exited(pm)
        release.set()
        relay.stop()

        self._assert_untouched(pm)

    def test_a_playstate_read_across_the_teardown_finds_mpv_dead(self):
        """C13, the relay's other half: a playstate is read on the relay's
        thread when it is delivered, so a read held across the exit must be
        refused by the handle the exit closed. Read anyway it would be live."""
        import types

        from jellyfin_mpv_shim import mpv_guard

        pm = h.build_player(player, test=self)
        pm._start_in_progress = False

        class ReadsThroughMpv(type(pm._player)):
            # The fake keeps properties as plain attributes, which no guard
            # can see; the real backends read this one through mpv.
            @property
            def playback_abort(self):
                if hasattr(type(self), "_get_property"):
                    return self._get_property("playback-abort")
                return self.command("get_property", "playback-abort")

        pm._player.__class__ = ReadsThroughMpv
        # A live read is not "stopped".
        pm._player.raw_properties["playback-abort"] = False
        pm._video = types.SimpleNamespace(item={"Name": "x"}, item_id="v1",
                                          parent=None,
                                          get_duration=lambda: 10.0)
        entered, release, got = (threading.Event(), threading.Event(), [])

        class Holding(type(pm)):
            # The read's first look past `_video`: held there, the mpv
            # reads that follow happen after the exit has taken mpv.
            @property
            def _start_in_progress(self):
                if not entered.is_set():
                    entered.set()
                    release.wait(5)
                return False

            @_start_in_progress.setter
            def _start_in_progress(self, value):
                pass

        pm.__class__ = Holding
        pm.on_playstate = got.append
        self.addCleanup(release.set)
        pm.push_playstate()
        self.assertTrue(entered.wait(5), "the playstate was never read")
        relay = pm._playstate_relay
        def release_once_taken():
            deadline = time.monotonic() + 10
            while (not mpv_guard.is_closed(pm._player)
                   and time.monotonic() < deadline):
                time.sleep(0.005)
            release.set()

        threading.Thread(target=release_once_taken, daemon=True).start()
        self._exited(pm)
        relay._thread.join(5)
        self.assertEqual([{"stopped": True}], got)
        self._assert_untouched(pm)

    def test_a_queued_audio_filter_task_after_the_exit_reaches_nothing(self):
        """The action thread runs queued tasks until its own step; an
        optical-mode filter decision there sent `af remove` to the
        terminated handle (2026-11-07-backlog-sweep-review CR2)."""
        pm = h.build_player(player, test=self)
        with mock.patch.object(player.settings, "audio_mode", "optical"):
            self._exited(pm)
            pm.put_task(pm.apply_audio_filters)
            pm.update()
        self._assert_untouched(pm)

    def test_a_build_in_flight_when_the_exit_takes_mpv_is_quit_by_it(self):
        """A re-open still building when the exit reaches the take: the take
        waits for it, and the exit quits the mpv it built. Not waiting, the
        build published its handle over the stand-in after the take, and
        that mpv was never quit."""
        import linecache
        import sys

        def parked_or_past_take(thread, deadline=5.0):
            # Parked on `_lock` (an RLock acquire has no Python frame), or
            # already past the take, which is the defect.
            end = time.monotonic() + deadline
            while time.monotonic() < end:
                if pm._mpv_exiting:
                    return True
                frame = sys._current_frames().get(thread.ident)
                if frame is not None:
                    line = linecache.getline(frame.f_code.co_filename,
                                             frame.f_lineno).strip()
                    if line.startswith("with") and "_lock" in line:
                        return True
                time.sleep(0.002)
            return False

        pm = h.build_player(player, test=self)
        pm.menu.is_menu_shown = False
        pm.mpvtk_active = False
        pm.trickplay = None
        stopped, release_exit = threading.Event(), threading.Event()
        constructing, release_build = threading.Event(), threading.Event()
        self.addCleanup(release_exit.set)
        self.addCleanup(release_build.set)
        reporter_stop = pm._reporter.stop

        def held_reporter_stop():
            reporter_stop()
            stopped.set()
            release_exit.wait(10)

        built = []
        construct = pm._construct_mpv

        def held_construct(*a, **kw):
            constructing.set()
            release_build.wait(10)
            built.append(construct(*a, **kw))
            return built[-1]

        with mock.patch.object(player.settings, "enable_gui", True), \
                mock.patch.object(player.settings, "osc_style", "mpvtk"), \
                mock.patch.object(player.settings, "thumbnail_enable", False), \
                mock.patch.object(player.settings, "mpv_ext_start", True):
            pm.idle_quit("test")
            pm._reporter.stop = held_reporter_stop
            pm._construct_mpv = held_construct
            exiting = threading.Thread(target=pm.terminate, daemon=True)
            exiting.start()
            self.assertTrue(stopped.wait(10), "the exit never stopped")
            reopener = threading.Thread(target=pm._reopen_mpv, daemon=True)
            reopener.start()
            self.assertTrue(constructing.wait(10), "the re-open never built")
            release_exit.set()
            self.assertTrue(parked_or_past_take(exiting),
                            "the exit neither waited nor took mpv")
            pm.journal.mark("build released")
            release_build.set()
            reopener.join(10)
            exiting.join(10)
            self.assertFalse(reopener.is_alive() or exiting.is_alive())

        self.assertEqual(1, len(built))
        self.assertIs(built[0], pm._player,
                      "the exit took something other than the mpv built")
        self.assertFalse(pm._mpv_alive)
        self.assertTrue(built[0].terminated, "the built mpv was not ended")
        after = pm.journal.since("test:build released")
        after.order("mpv.cmd:quit" if player.is_using_ext_mpv
                    else "mpv.quit", "mpv.terminate")

    def test_a_reopen_after_the_exit_builds_no_mpv(self):
        """A cast Play, a remote GoHome or the tray's library between the
        player step and the clients/UI steps (backlog-sweep-review C5)."""
        pm = h.build_player(player, test=self)
        self._exited(pm)
        for reopen in (pm._ensure_mpv, lambda: pm.set_browse_window(True),
                       lambda: pm.force_window(True)):
            try:
                reopen()
            except RuntimeError:
                pass            # _reopen_mpv refusing is the expected answer
        self._assert_untouched(pm)
        self.assertFalse(pm._mpv_alive)

    def test_a_reopen_finishing_as_the_exit_starts_draws_on_no_dead_mpv(self):
        """`on_mpv_recreated` runs after `_reopen_mpv` lets go of `_lock`, so
        a re-open that finishes as the user quits can still be attaching the
        browser when the exit quits mpv. Held there across terminate(), the
        loop it starts must end on its first call, refused by the handle:
        a command reaching a terminated libmpv is a SIGSEGV on quit."""
        from jellyfin_mpv_shim.mpvtk import app as mpvtk_app
        from jellyfin_mpv_shim.mpvtk_browser import ui as ui_mod

        pm = h.build_player(player, test=self)
        pm.menu.is_menu_shown = False
        pm.mpvtk_active = False
        # on_mpv_recreated imports playerManager by path; in the whole-suite
        # leg that can be another module's (see ConcurrentReopenTest).
        patch = mock.patch("jellyfin_mpv_shim.player.playerManager", pm)
        patch.start()
        self.addCleanup(patch.stop)

        drew_on, refused = [], []

        class App:
            def __init__(self, handle):
                self.handle = handle

            def run(self, build):
                # The renderer's first act on a fresh handle; the real loop
                # ends on `_mpv_errors` the same way.
                try:
                    self.handle.command("script-message", "mpvtk-draw")
                except player._mpv_errors:
                    refused.append(self.handle)
                    return
                drew_on.append(self.handle)

            def quit(self):
                pass

        class Browser:
            app = None
            strips = thumbs = None

            def set_app(self, app):
                self.app = app

            def build(self):
                pass

            reassert_window_state = invalidate = forget_cast_bitmap = build

        ui = ui_mod.UserInterface()
        ui._app = None
        ui._browser = Browser()
        pm.on_mpv_gone = ui.on_mpv_gone
        pm.on_mpv_recreated = ui.on_mpv_recreated

        attached, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        join = ui._join_render_loop

        def held_join():
            # on_mpv_recreated's first step after attach returns.
            if threading.current_thread().name == "reopener":
                attached.set()
                release.wait(10)
            return join()

        ui._join_render_loop = held_join
        original_attach = mpvtk_app.MpvtkApp.attach
        mpvtk_app.MpvtkApp.attach = staticmethod(
            lambda handle, ext=False: App(handle))
        self.addCleanup(setattr, mpvtk_app.MpvtkApp, "attach",
                        original_attach)

        with mock.patch.object(player.settings, "enable_gui", True), \
                mock.patch.object(player.settings, "osc_style", "mpvtk"), \
                mock.patch.object(player.settings, "thumbnail_enable", False), \
                mock.patch.object(player.settings, "mpv_ext_start", True):
            pm.idle_quit("test")
            pm.mpvtk_active = True
            reopener = threading.Thread(target=pm._reopen_mpv,
                                        name="reopener", daemon=True)
            reopener.start()
            self.assertTrue(attached.wait(10), "the re-open never attached")
            reopened = pm._player
            self._exited(pm)
            seen = len(reopened.commands)
            release.set()
            reopener.join(10)
            self.assertFalse(reopener.is_alive())
            if ui._thread is not None:
                ui._thread.join(5)

        self.assertTrue(reopened.terminated,
                        "the exit did not terminate the re-opened mpv")
        self.assertEqual([], drew_on,
                         "a render loop drew on the mpv the exit "
                         "terminated")
        self.assertEqual([reopened], refused,
                         "the render loop did not end on a refused call")
        self.assertEqual([], reopened.commands[seen:],
                         "the browser reached mpv after the exit "
                         "terminated it")


class CloseDrainsCallsInsideMpvTest(unittest.TestCase):
    """mpv is freed only after the calls already inside it have returned:
    freeing libmpv under a call is a SIGSEGV. Held in the fake's own class,
    beneath the guard, which is where a real call waits."""

    def test_idle_quit_waits_for_a_held_call_every_time(self):
        pm = h.build_player(player, test=self)
        pm.menu.is_menu_shown = False
        base = type(pm._player).__mro__[1]
        real = base.command
        inside, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)

        def command(self_, *args):
            if args and args[0] == "held":
                inside.set()
                release.wait(10)
                pm.journal.mark("held call returns")
                return None
            return real(self_, *args)

        with mock.patch.object(base, "command", command), \
                mock.patch.object(player.settings, "thumbnail_enable", False), \
                mock.patch.object(player.settings, "mpv_ext_start", True):
            for cycle in range(3):
                pm.mpvtk_active = False
                handle = pm._player
                inside.clear()
                release.clear()
                caller = threading.Thread(
                    target=lambda: handle.command("held"), daemon=True)
                caller.start()
                self.assertTrue(inside.wait(5))
                pm.journal.mark("cycle %d" % cycle)
                pm.idle_quit("test")
                term = pm._terminate_thread
                term.join(0.3)
                self.assertFalse(handle.terminated,
                                 "terminate() ran under a call in mpv")
                release.set()
                caller.join(5)
                term.join(5)
                self.assertTrue(handle.terminated)
                pm.journal.since("test:cycle %d" % cycle).order(
                    "test:held call returns", "mpv.terminate")
                pm._reopen_mpv()
                self.assertIsNot(handle, pm._player)


class AWindowCloseClosesTheHandleFirstTest(unittest.TestCase):
    """mpv's "shutdown" closes the handle and marks mpv dead in one step,
    which a handler after it can see: closed first and dead later would let a
    refused call win `_handle_mpv_disconnect` and run the lost-connection
    path (a stop report, stop_cmd) for a window the user closed. Running
    ahead of the others is libmpv's alone, so jsonipc is asked in the order
    where there is an "after"."""

    def test_three_closes_in_a_row(self):
        from jellyfin_mpv_shim import mpv_guard

        pm = h.build_player(player, test=self)
        with mock.patch.object(player.settings, "thumbnail_enable", False), \
                mock.patch.object(player.settings, "mpv_ext_start", True), \
                mock.patch.dict("os.environ",
                                JMS_FAKE_EVENT_ORDER="registered"):
            # build_player binds none of the shim's handlers; a re-open does.
            pm._mark_mpv_dead()
            pm._reopen_mpv()
            # Held, so mpv counts as dead only if the event itself did it:
            # the terminate thread marks it dead too.
            go = threading.Event()
            self.addCleanup(go.set)
            terminate = pm._terminate_mpv

            def held_terminate(*args, **kwargs):
                go.wait(10)
                terminate(*args, **kwargs)

            pm._terminate_mpv = held_terminate
            for cycle in range(3):
                handle = pm._player
                seen = []
                go.clear()

                def next_handler(_event, handle=handle):
                    term = pm._terminate_thread
                    seen.append((mpv_guard.is_closed(handle), pm._mpv_alive))
                    pm._handle_mpv_disconnect()
                    seen.append(pm._terminate_thread is term)

                handle.event_callback("shutdown")(next_handler)
                handle.fire_event("shutdown")
                self.assertEqual([(True, False), True], seen,
                                 "cycle %d: not closed and dead first, or "
                                 "the disconnect path ran" % cycle)
                go.set()
                pm._terminate_thread.join(5)
                self.assertTrue(handle.terminated)
                pm._reopen_mpv()
                self.assertIsNot(handle, pm._player)


class TheFakeRefusesATerminatedHandleTest(unittest.TestCase):
    """F50: the fake has to refuse what a real backend cannot take after
    terminate(), or no test here can see a path that commands dead mpv."""

    def test_calls_after_terminate_raise_what_the_shim_catches(self):
        handle = h.fake_mpv_class()()
        handle.terminate()
        observe = getattr(handle, "observe_property", None) or \
            handle.bind_property_observer
        for use in (lambda: handle.command("stop"),
                    lambda: handle.command_async("sub-add", "x"),
                    lambda: observe("pause", lambda *a: None),
                    lambda: handle.on_key_press("q")(lambda: None)):
            with self.assertRaises(player._mpv_errors):
                use()


class ClientManagerStopTest(unittest.TestCase):
    def _manager(self):
        from jellyfin_mpv_shim import clients as clients_module
        with mock.patch.object(clients_module.settings,
                               "health_check_interval", None):
            cm = clients_module.ClientManager()
        return cm

    def test_stop_is_prompt_with_inflight_reconnect_sleep(self):
        # A reconnect/retry loop parks on _stop_event.wait(long). stop() sets the
        # event, which must wake that sleep immediately instead of blocking
        # shutdown for the full backoff.
        cm = self._manager()

        woke = threading.Event()
        started = threading.Event()

        def fake_reconnect():
            started.set()
            # Would be wait(30) in connect_all's retry loop.
            if cm._stop_event.wait(30):
                woke.set()

        t = threading.Thread(target=fake_reconnect)
        t.start()
        self.assertTrue(started.wait(3))

        start = time.monotonic()
        cm.stop()
        t.join(3)
        elapsed = time.monotonic() - start

        self.assertTrue(woke.is_set(), "stop() did not wake the reconnect sleep")
        self.assertFalse(t.is_alive())
        self.assertLess(elapsed, 2.0, "stop() blocked on the reconnect backoff")

    def test_stop_drains_clients_and_is_idempotent(self):
        cm = self._manager()

        class FakeClient:
            def __init__(self):
                self.stopped = 0

            def stop(self):
                self.stopped += 1

        c = FakeClient()
        cm.clients["s1"] = c

        cm.stop()
        self.assertEqual(cm.clients, {}, "clients not drained by stop()")
        self.assertEqual(c.stopped, 1)
        self.assertTrue(cm.is_stopping)

        # Second stop() must be a harmless no-op (no re-stop, no error).
        cm.stop()
        self.assertEqual(cm.clients, {})
        self.assertEqual(c.stopped, 1, "idempotent stop() re-stopped a client")


if __name__ == "__main__":
    unittest.main()


class EndOfQueueTest(unittest.TestCase):
    """Reaching the end of a queue has to leave the player genuinely idle.

    Leaving _video set kept is_active() true, so once the browser re-loaded
    its background image (clearing playback-abort) the next timeline tick
    reported the finished item as *playing* again and the UI bounced back to
    the player with the ended video paused.
    """

    def _player(self):
        pm = h.build_player(player, test=self)
        pm._mpv_alive = True
        pm.should_send_timeline = True
        pm.send_timeline_stopped = lambda *a, **k: None
        pm.pushed = []
        pm.push_playstate = lambda stopped=False: pm.pushed.append(stopped)
        return pm

    def _video(self, has_next=False):
        class Parent:
            queue = []

            def __init__(self):
                self.has_next = has_next

        class Video:
            def __init__(self):
                self.parent = Parent()
                self.item = {"Name": "Ended", "Type": "Movie"}
                self.terminated = False

            def get_duration(self):
                return 100

            def set_played(self):
                pass

            def stream_release(self):
                return self.terminate_transcode

            def terminate_transcode(self):
                self.terminated = True

        return Video()

    def test_end_of_queue_clears_the_video(self):
        pm = self._player()
        pm._video = self._video()
        pm.finished_callback(True)
        self.assertIsNone(pm._video)
        self.assertFalse(pm.is_active())

    def test_end_of_queue_unloads_the_file(self):
        pm = self._player()
        video = self._video()
        pm._video = video
        pm.finished_callback(True)
        self.assertIn(("stop",), [tuple(c) for c in pm._player.commands])
        # The stream release is submitted, not called: it is a blocking round
        # trip and the browser returns to the library ahead of it (see
        # ReportingMixin.release_stream). Draining is the assertion that it
        # was really queued -- without it this passes on a race.
        self.assertTrue(pm._reporter.drain(5.0), "the release never ran")
        self.assertTrue(video.terminated)

    def test_end_of_queue_reports_stopped_once(self):
        pm = self._player()
        pm._video = self._video()
        pm.finished_callback(True)
        self.assertEqual(pm.pushed, [True])

    def test_mid_queue_does_not_stop(self):
        """With a next item, finished_callback advances instead."""
        pm = self._player()
        pm._video = self._video(has_next=True)
        played = []
        pm.play = lambda v: played.append(v)
        pm._video.parent.get_next = lambda: type("E", (), {"video": "next"})()
        pm.finished_callback(True)
        self.assertEqual(played, ["next"])
        self.assertEqual(pm.pushed, [])
