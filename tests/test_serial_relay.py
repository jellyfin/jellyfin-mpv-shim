"""SerialRelay: what the player's playstates go through to reach the browser
and MPRIS, one at a time and in order."""

# Run as a script, this is what puts the repo root on sys.path -- without
# it `jellyfin_mpv_shim` resolves to whatever is pip-installed. A no-op
# under `discover`; tests/test_module_paths.py is the guard.
if __name__ == "__main__":
    import os
    import sys

    sys.path.insert(0, os.path.dirname(
        os.path.dirname(os.path.abspath(__file__))))

import sys
import threading
import time
import unittest

sys.argv = [sys.argv[0]]      # importing the shim reaches args.get_args()

from jellyfin_mpv_shim.serial_relay import SerialRelay  # noqa: E402


def drain(relay, count, got, timeout=5.0):
    deadline = time.time() + timeout
    while len(got) < count and time.time() < deadline:
        time.sleep(0.01)


class SerialRelayTest(unittest.TestCase):
    def test_calls_from_many_threads_never_overlap(self):
        inside, peak, got = [0], [0], []
        lock = threading.Lock()

        def fn(n):
            with lock:
                inside[0] += 1
                peak[0] = max(peak[0], inside[0])
            time.sleep(0.002)
            with lock:
                inside[0] -= 1
            got.append(n)

        relay = SerialRelay(fn, "t-overlap")
        self.addCleanup(relay.stop)
        producers = [threading.Thread(target=lambda k=k: [relay(k * 100 + i)
                                                          for i in range(25)])
                     for k in range(4)]
        for p in producers:
            p.start()
        for p in producers:
            p.join()
        drain(relay, 100, got)
        self.assertEqual(len(got), 100)
        self.assertEqual(peak[0], 1, "two calls ran at once")
        for k in range(4):            # each producer's own order survives
            mine = [n for n in got if n // 100 == k]
            self.assertEqual(mine, sorted(mine))

    def test_a_call_that_raises_does_not_stop_the_next(self):
        got = []

        def fn(n):
            if n == 1:
                raise ValueError("boom")
            got.append(n)

        relay = SerialRelay(fn, "t-raise")
        self.addCleanup(relay.stop)
        with self.assertLogs("serial_relay", "ERROR"):
            for n in range(3):
                relay(n)
            drain(relay, 2, got)
        self.assertEqual(got, [0, 2])

    def test_stop_drops_what_is_queued_and_ends_the_thread(self):
        entered, release, got = threading.Event(), threading.Event(), []

        def fn(n):
            entered.set()
            release.wait(5)
            got.append(n)

        relay = SerialRelay(fn, "t-stop")
        for n in range(5):
            relay(n)
        self.assertTrue(entered.wait(5), "the first call never started")
        # Released once stop() has begun, from another thread: released
        # before it, the relay could run call 1 too; after it, stop's own
        # bounded join would sit out its timeout.
        def release_once_stopping():
            while not relay._stopped:
                time.sleep(0.001)
            release.set()

        threading.Thread(target=release_once_stopping, daemon=True).start()
        relay.stop(timeout=5)
        relay(99)                     # after stop: dropped, never raises
        self.assertFalse(relay._thread.is_alive())
        self.assertEqual(got, [0])

    def test_flush_waits_for_what_was_queued_before_it(self):
        got = []
        relay = SerialRelay(lambda n: (time.sleep(0.01), got.append(n)),
                            "t-flush")
        self.addCleanup(relay.stop)
        for n in range(5):
            relay(n)
        self.assertTrue(relay.flush(5))
        self.assertEqual(got, [0, 1, 2, 3, 4])


if __name__ == "__main__":
    unittest.main()
