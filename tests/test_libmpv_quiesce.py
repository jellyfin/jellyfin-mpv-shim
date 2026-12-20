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

import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

sys.argv = [sys.argv[0]]      # importing the shim reaches args.get_args()

from jellyfin_mpv_shim import mpv_guard  # noqa: E402
from jellyfin_mpv_shim import player as player_module  # noqa: E402
from jellyfin_mpv_shim.player import PlayerManager  # noqa: E402


class _Handle:
    """Journals the teardown, with python-mpv's event surface: one list of
    callbacks, walked live, and "shutdown" delivered on another thread after
    `quit()`. ``wedged`` is a core that ignores the quit. ``raced`` is the
    event thread getting there first, where registering a handler raises
    (`MPV.event_callback` calls `check_core_alive`)."""

    def __init__(self, core_shutdown=False, wedged=False, raced=False):
        self.__dict__["journal"] = []
        self.__dict__["callbacks"] = []
        self.__dict__["core_shutdown"] = core_shutdown
        self.__dict__["wedged"] = wedged
        self.__dict__["raced"] = raced

    def event_callback(self, name):
        def register(callback):
            if self.raced or self.core_shutdown:
                raise player_module.mpv.ShutdownError(
                    "libmpv core has been shutdown")
            self.callbacks.append(callback)
            return callback
        return register

    def register_event_callback(self, callback):
        self.callbacks.append(callback)

    def quit(self):
        self.journal.append("quit")
        if not self.wedged:
            threading.Thread(target=self._shut_down, daemon=True).start()

    def _shut_down(self):
        self.__dict__["core_shutdown"] = True
        self.journal.append("shutdown")
        for callback in self.callbacks:         # live, as MPV._loop does
            callback(None)

    def terminate(self):
        self.journal.append("terminate")


class _Live(_Handle):
    """`_Handle` with a python-mpv-shaped surface for `mpv_guard`: commands,
    an observer call, and attribute reads through `_get_property`.
    ``hold`` parks the next command inside the backend until released."""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.hold = None
        self.inside = threading.Event()

    def _jms_write(self, name, value):
        object.__setattr__(self, name, value)

    def _get_property(self, name):
        self.journal.append(("read", name))

    def __getattr__(self, name):
        if name.startswith("_"):
            raise AttributeError(name)
        return self._get_property(name)

    def command(self, *args):
        if self.hold is not None:
            self.inside.set()
            self.hold.wait(10)
        # On the way out: recorded on entry, a terminate that did not wait
        # for it journals the same order as one that did.
        self.journal.append(("cmd",) + args)

    def observe_property(self, name, handler):
        self.journal.append(("observe", name))


def live_handle():
    handle = mpv_guard.guarded(_Live)()
    mpv_guard.arm(handle, refuse_with=player_module._mpv_refusal())
    return handle


QUIESCE = ("quit", "shutdown", "terminate")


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
        """The core went down between the look and the registration."""
        with self.assertLogs("player", "DEBUG") as logs:
            journal = self.terminate(_Handle(raced=True))
        self.assertEqual(["terminate"], journal)
        self.assertNotIn("cleanly", "".join(logs.output),
                         "an ordinary end was logged as a failed one")

    def test_the_wait_for_shutdown_never_takes_its_handler_back(self):
        """python-mpv walks that list while "shutdown" is delivered: an
        unregister from this thread can make it step over the callback
        behind, which is the guard's wait for the event client."""
        handle = _Handle()
        self.terminate(handle)
        self.assertEqual(1, len(handle.callbacks))

    def test_a_core_already_down_is_not_asked_again(self):
        # The user closed the window: the event has been and gone, and a
        # wait for it would only sit out the timeout.
        journal = self.terminate(_Handle(core_shutdown=True))
        self.assertEqual(1, journal.count("terminate"))
        self.assertNotIn("quit", journal)

    def test_a_wedged_core_is_destroyed_anyway(self):
        started = time.monotonic()
        with mock.patch.object(player_module, "MPV_QUIT_WAIT", 0.3):
            journal = self.terminate(_Handle(wedged=True))
        # Less than the 0.3 s: a Windows wait ends up to a tick early.
        self.assertGreaterEqual(time.monotonic() - started, 0.25,
                                "destroyed without waiting for the quit")
        self.assertEqual(["quit", "terminate"], journal)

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
            pm._quit_mpv_at_exit(*pm._take_mpv_for_exit())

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

    def test_a_call_still_inside_mpv_past_the_drain_leaves_it_unfreed(self):
        """A render loop that outlived its join, wedged inside libmpv: the
        exit quits mpv and waits for the call, and when the wait runs out it
        leaves the free to os._exit -- freeing under the call is the
        SIGSEGV. (decision 8 of .git/plan/2026-11-21-mpv-ownership-refactor)"""
        handle = live_handle()
        handle.hold = threading.Event()
        self.addCleanup(handle.hold.set)
        loop = threading.Thread(target=handle.command, args=("draw",),
                                daemon=True)
        loop.start()
        self.assertTrue(handle.inside.wait(5))
        pm = self.pm(handle)
        with mock.patch.object(player_module, "MPV_QUIT_WAIT", 0.2), \
                self.assertLogs("mpv_guard", "WARNING") as logs:
            self.exit(pm)
        assert_in_order(self, handle.journal, *QUIESCE[:-1])
        self.assertNotIn("terminate", handle.journal)
        self.assertIn("not freeing", "\n".join(logs.output))
        # Released, it is freed by the next close, and only once.
        handle.hold.set()
        loop.join(5)
        self.assertTrue(mpv_guard.close(handle, 1))
        self.assertTrue(mpv_guard.close(handle, 1))
        self.assertEqual(1, handle.journal.count("terminate"))

    def test_a_call_that_returns_within_the_drain_is_waited_for(self):
        handle = live_handle()
        handle.hold = threading.Event()
        loop = threading.Thread(target=handle.command, args=("draw",),
                                daemon=True)
        loop.start()
        self.assertTrue(handle.inside.wait(5))
        threading.Timer(0.2, handle.hold.set).start()
        self.exit(self.pm(handle))
        loop.join(5)
        assert_in_order(self, handle.journal, *QUIESCE[:-1],
                        ("cmd", "draw"), "terminate")

    def test_everything_but_the_teardown_finds_mpv_dead(self):
        handle = live_handle()
        pm = self.pm(handle)
        self.exit(pm)
        self.assertFalse(pm._mpv_alive)
        self.assertTrue(pm._mpv_exiting)
        seen = len(handle.journal)
        for use in (lambda: pm._player.command("stop"),
                    lambda: pm._player.pause,
                    lambda: setattr(pm._player, "pause", True),
                    lambda: pm._player.observe_property("pause", print)):
            with self.assertRaises(player_module._mpv_errors):
                use()
        self.assertEqual([], handle.journal[seen:],
                         "a refused call reached mpv")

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
                with mock.patch.object(player_module, "mpv_quit_wait",
                                       lambda: 0.1), \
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
                self.assertTrue(pm._mpv_exiting)
                assert_in_order(self, handle.journal, *QUIESCE)


#: A real libmpv, the player's own `_terminate_mpv`, and a mark for each
#: thing the order is about. In a child process: what these guard against is
#: an abort. `import player` opens the app's own mpv, as it does above.
_REAL = """
import os, sys, tempfile, threading, time
sys.path.insert(0, sys.argv[1])
os.environ["XDG_CONFIG_HOME"] = os.environ["APPDATA"] = tempfile.mkdtemp()
sys.argv = sys.argv[:1]
from concurrent.futures import Future
from jellyfin_mpv_shim import mpv_guard, player
mpv = player.mpv
log, t0 = [], time.monotonic()
def mark(what):
    log.append((what, time.monotonic() - t0))
destroy, free = mpv._mpv_destroy, mpv.MPV.terminate
freed = threading.Event()
def _destroy(handle):
    mark("event client freed"); destroy(handle); freed.set()
def _free(self):
    mark("terminate"); free(self)
mpv._mpv_destroy, mpv.MPV.terminate = _destroy, _free
pm = player.PlayerManager.__new__(player.PlayerManager)
pm._mpv_alive, pm.on_mpv_terminated = True, None
p = pm._player = mpv_guard.guarded(mpv.MPV)(
    vo="null", ao="null", idle="yes", config=False)
mpv_guard.arm(p, refuse_with=mpv.ShutdownError)
%s
for what, at in log:
    print("%%-22s %%.6f" %% (what, at))
sys.stdout.flush()
# As the app ends (exit_watchdog). Python's own teardown with a live mpv in
# the process crashes by itself, 138 of 192 with nothing but the import.
os._exit(0)
"""

#: A call held inside `observe_property`, the player's and the browser's
#: handlers registered, and the bounds short.
_HELD = """
player.MPV_QUIT_WAIT = mpv_guard.DRAIN_WAIT = 0.3
inside, release = threading.Event(), threading.Event()
returned = threading.Event()
observe = mpv.MPV.observe_property
def held(self, name, handler):
    observe(self, name, handler)
    if name == "time-pos":
        inside.set(); release.wait(20); mark("call returned")
        returned.set()
mpv.MPV.observe_property = held
for who in ("player", "browser"):
    p.event_callback("shutdown")(lambda _e, who=who: mark(who + " told"))
threading.Thread(target=p.observe_property, args=("time-pos", print),
                 daemon=True).start()
inside.wait(5)
"""


@unittest.skipUnless(hasattr(player_module.mpv, "ShutdownError"),
                     "libmpv backend not loaded")
class ARealLibmpvEndsInOrderTest(unittest.TestCase):

    def run_child(self, body):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        started = time.monotonic()
        child = subprocess.run(
            [sys.executable, "-c", _REAL % body, root],
            capture_output=True, text=True, timeout=60)
        self.assertEqual(0, child.returncode, child.stderr[-800:])
        marks = {}
        for line in child.stdout.splitlines():
            name, _, at = line.rpartition(" ")
            try:
                marks.setdefault(name.strip(), float(at))
            except ValueError:
                pass
        return marks, child, time.monotonic() - started

    def assert_held_until_the_call_returns(self, marks):
        for who in ("player told", "browser told"):
            self.assertLess(marks[who], marks["call returned"] - 0.8,
                            "%s only once the call had returned" % who)
        self.assertGreaterEqual(
            marks["event client freed"], marks["call returned"],
            "the event client was freed under the call inside it")

    def test_the_window_closing_under_a_stuck_call(self):
        """mpv ends by itself, a call on its event client stuck past every
        bound: the handlers hear of it at once, nothing is freed under the
        call, and closing the handle gives up unfreed rather than wait."""
        marks, child, _took = self.run_child(_HELD + """
p.command("quit")
time.sleep(0.2)
print("closed", mpv_guard.close(p, 0.3)); mark("close returned")
time.sleep(0.6)
release.set(); returned.wait(5); freed.wait(5); time.sleep(0.2)
print("closed again", mpv_guard.close(p, 5))
""")
        self.assert_held_until_the_call_returns(marks)
        self.assertLess(marks["close returned"], marks["call returned"])
        self.assertIn("closed False", child.stdout)
        self.assertIn("closed again True", child.stdout)

    def test_our_own_quit_under_a_stuck_call(self):
        """The same through `_terminate_mpv`, with the pause that made the
        library's own wait step over the guard's, ten times in ten: it took
        its handler out of the list as soon as "shutdown" resolved it."""
        marks, _child, _took = self.run_child(_HELD + """
class Slow(Future):
    def set_result(self, result):
        super().set_result(result); time.sleep(0.3)
mpv.Future = Slow
pm._terminate_mpv(p); mark("terminate returned")
time.sleep(1)
release.set(); returned.wait(5); freed.wait(5)
""")
        self.assert_held_until_the_call_returns(marks)
        self.assertLess(marks["terminate returned"], marks["call returned"])
        self.assertNotIn("terminate", marks, "freed under the stuck call")

    def test_a_call_stuck_for_good_does_not_hold_the_exit(self):
        _marks, _child, took = self.run_child(_HELD + """
pm._terminate_mpv(p)
""")
        self.assertLess(took, 15)

    def test_an_observer_raising_during_quit_does_not_end_the_wait(self):
        """python-mpv hands an observer's exception to whoever waits through
        the library, and the wait ended there: terminate raced the observers
        still to come."""
        marks, _child, _took = self.run_child("""
def bad(_name, value):
    if value == 41:
        mark("observer raised"); raise RuntimeError("an observer raised")
def slow(_name, value):
    if value:
        time.sleep(0.8); mark("slow observer done")
p.observe_property("volume", bad)
p.observe_property("mute", slow)
time.sleep(0.5)             # their first values, while mpv is still starting
p.event_callback("shutdown")(lambda _e: mark("shutdown"))
quit = type(p).quit
def quit_after_a_change(self, code=None):
    self.command("set", "volume", "41"); time.sleep(0.3)
    self.command("set", "mute", "yes"); quit(self)
type(p).quit = quit_after_a_change
pm._terminate_mpv(p); freed.wait(5)
""")
        self.assertLess(marks["observer raised"], marks["slow observer done"])
        self.assertLess(marks["shutdown"], marks["terminate"])


class TwoClosersTest(unittest.TestCase):
    """The shim's close acts on "freed" -- it releases the buffers mpv reads
    by address -- so it may not say so while another closer is still
    freeing. A library's own terminate() may not wait for that: jsonipc's
    runs on the reader thread the free is joining."""

    def held_free(self):
        handle = live_handle()
        freeing, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)

        def terminate(_self):
            freeing.set()
            release.wait(10)
            handle.journal.append("terminate")

        patch = mock.patch.object(_Live, "terminate", terminate)
        # `guarded` bound the base's method when it made the class.
        self.addCleanup(mpv_guard._classes.pop, _Live, None)
        patch.start()
        self.addCleanup(patch.stop)
        mpv_guard._classes.pop(_Live, None)
        handle = live_handle()
        first = threading.Thread(target=handle.terminate, daemon=True)
        first.start()
        self.assertTrue(freeing.wait(5))
        return handle, release

    def test_the_shims_close_reports_freed_only_when_it_is(self):
        handle, release = self.held_free()
        answer = []
        second = threading.Thread(
            target=lambda: answer.append(mpv_guard.close(handle, 1)),
            daemon=True)
        second.start()
        second.join(0.5)
        self.assertEqual([], answer, "reported freed during the free")
        release.set()
        second.join(5)
        self.assertEqual([True], answer)
        self.assertEqual(1, handle.journal.count("terminate"))

    def test_a_free_that_never_ends_is_not_reported_as_one(self):
        handle, _release = self.held_free()
        with mock.patch.object(mpv_guard, "FREE_WAIT", 0.2), \
                self.assertLogs("mpv_guard", "WARNING"):
            self.assertFalse(mpv_guard.close(handle, 1))

    def test_the_librarys_own_terminate_returns_at_once(self):
        handle, _release = self.held_free()
        started = time.monotonic()
        handle.terminate()
        self.assertLess(time.monotonic() - started, 0.5)


#: An mpv script that works at "shutdown" for as long as it is told and then
#: leaves a mark. mpv does not end by itself before its scripts have.
_SLOW_SCRIPT = """
mp.register_event("shutdown", function()
    local till = mp.get_time() + %s
    while mp.get_time() < till do end
    local f = io.open(%r, "w"); f:write("done"); f:close()
end)
"""


class AtTheExitMpvGetsItsTimeTest(unittest.TestCase):
    """`mpv_quit_wait_secs`, against a real mpv whose script is busy when the
    app exits. One second and six around a script that needs three: the
    default's shape, without its ten seconds."""

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.mark = os.path.join(self.dir, "mark").replace("\\", "/")
        self.script = os.path.join(self.dir, "slow.lua")

    def write_script(self, seconds):
        with open(self.script, "w", encoding="utf-8") as fh:
            fh.write(_SLOW_SCRIPT % (seconds, self.mark))

    def external(self, **kwargs):
        try:
            import python_mpv_jsonipc
        except Exception as error:
            self.skipTest("python-mpv-jsonipc is not importable: %s" % error)
        if shutil.which("mpv") is None:
            self.skipTest("no mpv binary")
        patch = mock.patch.object(python_mpv_jsonipc, "TIMEOUT", 5)
        patch.start()       # what `bound_ipc_replies` does at the exit
        self.addCleanup(patch.stop)
        handle = mpv_guard.guarded(python_mpv_jsonipc.MPV)(
            vo="null", ao="null", idle="yes", config="no",
            script=self.script, discard_output=True, **kwargs)
        mpv_guard.arm(handle)
        return handle

    def exit(self, handle, wait):
        pm = PlayerManager.__new__(PlayerManager)
        pm._player = handle
        pm._mpv_alive = True
        pm._lock = threading.RLock()
        pm._terminate_thread = None
        pm.on_mpv_terminated = pm.on_mpv_gone = None
        with mock.patch.object(player_module, "is_using_ext_mpv", True), \
                mock.patch.object(player_module.settings,
                                  "mpv_quit_wait_secs", wait), \
                mock.patch.object(player_module.settings, "mpv_ext_start",
                                  handle.mpv_process is None):
            started = time.monotonic()
            pm._quit_mpv_at_exit(*pm._take_mpv_for_exit())
            return time.monotonic() - started

    def test_an_mpv_that_will_not_quit_is_gone_when_the_app_is(self):
        self.write_script(60)
        handle = self.external()
        process = handle.mpv_process.process
        self.addCleanup(process.kill)
        if os.name == "posix":      # ... nor hears a SIGTERM
            process.send_signal(signal.SIGSTOP)
        took = self.exit(handle, 1)
        self.assertIsNotNone(process.poll(), "left running behind the app")
        self.assertLess(took, 4)

    def test_a_script_is_cut_off_at_the_wait_and_finishes_within_it(self):
        self.write_script(3)
        for wait, finishes in ((1, False), (6, True)):
            with self.subTest(wait=wait):
                handle = self.external()
                process = handle.mpv_process.process
                self.addCleanup(process.kill)
                self.exit(handle, wait)
                self.assertIsNotNone(process.poll())
                self.assertEqual(finishes, os.path.exists(self.mark))

    def test_an_mpv_the_user_started_survives(self):
        self.write_script(0)
        name = ("jms-test-%d" % os.getpid() if os.name == "nt"
                else os.path.join(self.dir, "ipc"))
        mpv_bin = shutil.which("mpv")
        if mpv_bin is None:
            self.skipTest("no mpv binary")
        process = subprocess.Popen(
            [mpv_bin, "--idle", "--no-config", "--vo=null", "--ao=null",
             "--terminal=no", "--input-ipc-server=" + name],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(process.wait, 10)
        self.addCleanup(process.kill)
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and os.name != "nt" \
                and not os.path.exists(name):
            time.sleep(0.05)
        handle = self.external(start_mpv=False, ipc_socket=name)
        self.assertIsNone(handle.mpv_process)
        self.exit(handle, 1)
        time.sleep(0.5)
        self.assertIsNone(process.poll(), "an mpv of the user's was ended")

    @unittest.skipUnless(hasattr(player_module.mpv, "ShutdownError"),
                         "libmpv backend not loaded")
    def test_the_same_wait_for_the_in_process_mpv(self):
        """Nothing to kill there, and the same cut-off: the process ends."""
        self.write_script(3)
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        for wait, finishes in ((1, False), (6, True)):
            with self.subTest(wait=wait):
                body = """
p.command("load-script", %r); time.sleep(0.7)
player.settings.mpv_quit_wait_secs = %d
pm._lock, pm._terminate_thread, pm.on_mpv_gone = threading.RLock(), None, None
pm._quit_mpv_at_exit(*pm._take_mpv_for_exit())
""" % (self.script.replace("\\", "/"), wait)
                child = subprocess.run(
                    [sys.executable, "-c", _REAL % body, root],
                    capture_output=True, text=True, timeout=60)
                self.assertEqual(0, child.returncode, child.stderr[-800:])
                self.assertEqual(finishes, os.path.exists(self.mark))


class QuitExtMpvTest(unittest.TestCase):
    def test_a_broken_pipe_on_quit_still_waits_for_the_process(self):
        # The quit may have landed: mpv can exit before its reply is written.
        player = mock.Mock()
        player.command.side_effect = BrokenPipeError
        PlayerManager._quit_ext_mpv(player)
        player.mpv_process.process.wait.assert_called_once_with(
            player_module.mpv_quit_wait())

    def test_the_wait_is_the_setting_and_never_below_a_second(self):
        for setting, wait in ((5, 5), (12, 12), (1, 1), (0, 1), (-3, 1)):
            with mock.patch.object(player_module.settings,
                                   "mpv_quit_wait_secs", setting):
                self.assertEqual(wait, player_module.mpv_quit_wait())

    def test_the_watchdog_allows_for_a_longer_wait(self):
        """`arm` covers the whole shutdown: at the default it is untouched,
        and a longer wait for mpv is not a wedged step."""
        from jellyfin_mpv_shim import exit_watchdog, mpv_shim

        for setting, extra in ((5, 0), (1, 0), (60, 55)):
            with mock.patch.object(player_module.settings,
                                   "mpv_quit_wait_secs", setting):
                self.assertEqual(exit_watchdog.SHUTDOWN_DEADLINE + extra,
                                 mpv_shim.shutdown_deadline())


if __name__ == "__main__":
    unittest.main()
