"""One callback, one call at a time, in the order the calls arrived.

That is all it guarantees. It does not make what a call carries current: a
value built before it was queued is as old when it runs as when it was built.
A caller that needs the state as of delivery queues the read, not the value
-- which is what the player's playstates do (`player_reporting`).

Its own thread: the playstate handler's yield path waits on the player lock
(on_browse_leave -> enable_osc), which is held for a whole playback start.
"""

import logging
import queue
import threading

log = logging.getLogger("serial_relay")

_STOP = object()


class SerialRelay:
    def __init__(self, fn, name):
        self._fn = fn
        self._queue = queue.Queue()
        self._stopped = False
        self._thread = threading.Thread(target=self._run, name=name,
                                        daemon=True)
        self._thread.start()

    def __call__(self, *args):
        """Queue a call; never blocks the caller. Dropped once stopped."""
        if not self._stopped:
            self._queue.put(args)

    def _run(self):
        while True:
            args = self._queue.get()
            if args is _STOP:
                return
            if isinstance(args, threading.Event):
                args.set()          # flush(): everything before it has run
                continue
            if self._stopped:
                continue
            try:
                self._fn(*args)
            except Exception:
                log.exception("%s failed", self._thread.name)

    def flush(self, timeout=2.0):
        """Wait until every call queued before this one has run. Returns
        False on a timeout, a stopped relay, or from the relay's own thread,
        which would wait on itself."""
        if self._stopped or threading.current_thread() is self._thread:
            return False
        done = threading.Event()
        self._queue.put(done)
        return done.wait(timeout)

    def stop(self, timeout=2.0):
        """Drop anything still queued and end the thread. Bounded: a call in
        progress may be waiting on the player lock during shutdown, and the
        thread is a daemon, so the process does not wait on it."""
        self._stopped = True
        self._queue.put(_STOP)
        if threading.current_thread() is not self._thread:
            self._thread.join(timeout)
