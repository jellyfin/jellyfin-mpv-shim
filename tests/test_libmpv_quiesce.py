"""libmpv is shut down, and its "shutdown" seen, before the handle goes.

python-mpv's terminate() destroys the handle and only then joins its event
thread, so an observer still running read a freed handle -- a SIGSEGV in
mpv_get_property, 12 of 20 idle-quit re-opens on the Kubuntu VM. The order
here is the one python-mpv's own warning gives: quit, wait for "shutdown",
terminate.
"""

# Run as a script, this is what puts the repo root on sys.path -- without
# it `jellyfin_mpv_shim` resolves to whatever is pip-installed. A no-op
# under `discover`; tests/test_module_paths.py is the guard.
if __name__ == "__main__":
    import os
    import sys

    sys.path.insert(0, os.path.dirname(
        os.path.dirname(os.path.abspath(__file__))))

import contextlib
import sys
import threading
import unittest
from unittest import mock

sys.argv = [sys.argv[0]]      # importing the shim reaches args.get_args()

from jellyfin_mpv_shim import player as player_module  # noqa: E402
from jellyfin_mpv_shim.player import PlayerManager  # noqa: E402


class _Handle:
    """Journals the teardown, with python-mpv's wait signature. "shutdown"
    usually resolves the wait normally; ``raced`` is the other exit, the
    event thread getting there first and check_core_alive() raising
    ShutdownError. ``wedged`` makes the wait time out. ``observer_raises``
    is an app observer raising while quit() winds the core down: with
    ``catch_errors`` python-mpv hands that exception to the wait."""

    def __init__(self, core_shutdown=False, wedged=False, raced=False,
                 observer_raises=False):
        self.journal = []
        self.core_shutdown = core_shutdown
        self.wedged = wedged
        self.raced = raced
        self.observer_raises = observer_raises

    @contextlib.contextmanager
    def prepare_and_wait_for_event(self, *events, cond=lambda evt: True,
                                   timeout=None, catch_errors=True):
        self.journal.append(("wait", events))
        yield
        if self.observer_raises and catch_errors:
            raise RuntimeError("an observer raised during quit")
        if self.wedged:
            raise TimeoutError()
        self.journal.append("shutdown seen")
        if self.raced:
            raise player_module.mpv.ShutdownError(
                "libmpv core has been shutdown")

    def quit(self):
        self.journal.append("quit")

    def terminate(self):
        self.journal.append("terminate")


QUIESCE = (("wait", ("shutdown",)), "quit", "shutdown seen", "terminate")


def assert_in_order(test, journal, *events):
    """`events` appear in `journal` in this order, others allowed between:
    ordering claims are subsequences, never equality (docs/testing.md §5)."""
    rest = iter(journal)
    if not all(any(seen == event for seen in rest) for event in events):
        test.fail("expected %r in this order in %r" % (events, journal))


class TerminateQuiescesFirstTest(unittest.TestCase):
    def pm(self, handle):
        pm = PlayerManager.__new__(PlayerManager)
        pm._player = handle
        pm._mpv_alive = True
        pm.on_mpv_terminated = None
        return pm

    def terminate(self, handle, ext=False):
        with mock.patch.object(player_module, "is_using_ext_mpv", ext):
            self.pm(handle)._terminate_mpv(handle)
        return handle.journal

    def test_the_core_is_down_before_the_handle_is_destroyed(self):
        journal = self.terminate(_Handle())
        assert_in_order(self, journal, *QUIESCE)
        self.assertEqual(1, journal.count("terminate"))

    @unittest.skipUnless(hasattr(player_module.mpv, "ShutdownError"),
                         "libmpv backend not loaded")
    def test_shutdown_reached_by_the_event_thread_first(self):
        journal = self.terminate(_Handle(raced=True))
        assert_in_order(self, journal, *QUIESCE)
        self.assertEqual(1, journal.count("terminate"))

    def test_an_observer_raising_during_quit_does_not_end_the_wait(self):
        journal = self.terminate(_Handle(observer_raises=True))
        assert_in_order(self, journal, *QUIESCE)
        self.assertEqual(1, journal.count("terminate"))

    def test_a_core_already_down_is_not_asked_again(self):
        # The user closed the window: the event has been and gone, and a
        # wait for it would only sit out the timeout.
        journal = self.terminate(_Handle(core_shutdown=True))
        self.assertEqual(1, journal.count("terminate"))
        self.assertNotIn("quit", journal)
        self.assertNotIn(("wait", ("shutdown",)), journal)

    def test_a_wedged_core_is_destroyed_anyway(self):
        journal = self.terminate(_Handle(wedged=True))
        self.assertEqual("terminate", journal[-1])
        self.assertIn("quit", journal)

    def test_external_mpv_is_terminated_as_before(self):
        # A process and a socket: there is no in-process handle to race.
        journal = self.terminate(_Handle(), ext=True)
        self.assertEqual(1, journal.count("terminate"))
        self.assertNotIn("quit", journal)


class QuitAtExitTest(unittest.TestCase):
    """#866: app exit quits libmpv, and the browser stops drawing first. A
    render-loop command during mpv_terminate_destroy was a SIGSEGV, 7 of 40
    quits straight after login, when the UIs were told after the start."""

    def pm(self, handle):
        pm = PlayerManager.__new__(PlayerManager)
        pm._player = handle
        pm._mpv_alive = True
        pm._lock = threading.RLock()
        pm._terminate_thread = None
        pm.on_mpv_terminated = None
        pm.on_mpv_gone = lambda: handle.journal.append("UIs told")
        return pm

    @staticmethod
    def exit(pm):
        """What terminate() does once playback is stopped."""
        with mock.patch.object(player_module, "is_using_ext_mpv", False):
            pm._quit_libmpv_at_exit(*pm._take_mpv_for_exit())

    def test_uis_stop_before_the_handle_is_touched_and_it_is_joined(self):
        handle = _Handle()
        self.exit(self.pm(handle))
        # Returned only after terminate ran: exit_watchdog's os._exit is next.
        self.assertEqual("UIs told", handle.journal[0])
        assert_in_order(self, handle.journal, *QUIESCE)
        self.assertEqual(1, handle.journal.count("terminate"))

    def test_an_mpv_already_gone_is_left_alone(self):
        handle = _Handle()
        pm = self.pm(handle)
        pm._mpv_alive = False
        self.exit(pm)
        self.assertEqual([], handle.journal)

    def test_a_render_loop_still_running_gets_mpv_quit_but_not_destroyed(self):
        # The loop holds the real handle, which the stand-in cannot cover,
        # and terminating under it is the SIGSEGV above.
        handle = _Handle()
        pm = self.pm(handle)
        pm.on_mpv_gone = lambda: False
        with self.assertLogs("player", "WARNING"):
            self.exit(pm)
        assert_in_order(self, handle.journal, *QUIESCE[:-1])
        self.assertNotIn("terminate", handle.journal)

    def test_everything_but_the_teardown_finds_mpv_dead(self):
        handle = _Handle()
        pm = self.pm(handle)
        self.exit(pm)
        self.assertFalse(pm._mpv_alive)
        self.assertTrue(pm._mpv_exiting)
        for use in (lambda: pm._player.command("stop"),
                    lambda: pm._player.pause,
                    lambda: setattr(pm._player, "pause", True),
                    lambda: pm._player.observe_property("pause", print)):
            with self.assertRaises(player_module._mpv_errors):
                use()

    def test_a_terminate_that_outlives_the_join_is_logged(self):
        """Either join: the exit goes on to os._exit with mpv still being
        destroyed, which is worth a line in the log."""
        release = threading.Event()
        self.addCleanup(release.set)
        for which in ("this exit's", "one already running"):
            with self.subTest(terminate=which):
                handle = _Handle()
                handle.terminate = lambda: release.wait(5)
                pm = self.pm(handle)
                if which == "one already running":
                    pm._mpv_alive = False
                    pm._terminate_thread = threading.Thread(
                        target=release.wait, args=(5,), daemon=True)
                    pm._terminate_thread.start()
                with mock.patch.object(player_module, "MPV_QUIT_WAIT", -1.9), \
                        self.assertLogs("player", "WARNING") as logs:
                    self.exit(pm)
                self.assertIn("did not finish", "\n".join(logs.output))

    def test_a_step_before_the_take_raising_still_quits_mpv(self):
        """terminate() is main's first shutdown step: a raise before the
        take must not leave the real handle in `_player` for the steps
        after it (docs/architecture.md: one component failing to stop
        must not strand the rest)."""
        for failing in ("_save_window_geometry", "stop", "stop_playstates"):
            with self.subTest(failing=failing):
                handle = _Handle()
                pm = self.pm(handle)
                pm.syncplay = mock.Mock(in_group=lambda: False)
                pm._reporter = mock.Mock()
                pm.trickplay = None
                for step in ("_save_window_geometry", "stop",
                             "stop_playstates"):
                    setattr(pm, step, mock.Mock())
                getattr(pm, failing).side_effect = BrokenPipeError
                with mock.patch.object(player_module, "is_using_ext_mpv",
                                       False), \
                        self.assertRaises(BrokenPipeError):
                    PlayerManager.terminate(pm)
                self.assertIsInstance(pm._player, player_module._ExitedMpv)
                assert_in_order(self, handle.journal, *QUIESCE)


class QuitExtMpvTest(unittest.TestCase):
    def test_a_broken_pipe_on_quit_still_waits_for_the_process(self):
        # The quit may have landed: mpv can exit before its reply is written.
        player = mock.Mock()
        player.command.side_effect = BrokenPipeError
        PlayerManager._quit_ext_mpv(player)
        player.mpv_process.process.wait.assert_called_once_with(
            player_module.MPV_QUIT_WAIT)


if __name__ == "__main__":
    unittest.main()
