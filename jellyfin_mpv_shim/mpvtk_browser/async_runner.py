"""Off-thread work with epoch-guarded staleness.

Owns the epoch — a monotonic counter meaning "navigation has moved on" — its
lock and the worker pool. Reading the epoch from anywhere is fine and
expected; *advancing* it is this module's job alone, which
``tests/test_source_invariants.py`` enforces.

**The lock protects writers from each other, not from the reader.** The
browser's ``build()`` reads route data unlocked, which is safe only because
every writer ends with ``invalidate()``. Do not "fix" it by locking the
reader.

``run()`` has three arms and all three have bitten. The rule to have before
writing a callback: a guard that must not outlive the call goes in
``always=``, never in ``on_done`` or ``on_error`` -- past the epoch BOTH of
those are dropped. ``on_error`` is deliberately not epoch-gated at all, which
puts the burden on the handler. Each arm and the bug behind it: see
docs/browser-shell.md section 2; ``tests/test_async_runner.py`` pins them.
"""

import logging
import threading

from concurrent.futures import ThreadPoolExecutor

log = logging.getLogger("mpvtk_browser.async_runner")

#: Pool width. Four is enough to overlap a route load with the client
#: mutations a screen issues, and small enough that a slow server cannot
#: fan out into dozens of sockets. Jobs that can take minutes must not run
#: here at all — see ``MpvtkBrowser._run_long``.
WORKERS = 4


def claim(holder, key, name):
    """Mark ``name`` in flight in ``holder[key]``, for one request.

    Returns ``(holds, release)``. ``release`` removes this request's own mark
    and nothing else, so it is safe as ``always`` even after a newer request
    for the same ``name`` has replaced it -- a set of names could only
    discard the newer one's mark, and the next repaint then asked again.
    ``holds()`` is whether ``holder[key]`` is still the container this
    request registered in: whoever replaces the result set or the page size
    replaces or drops that container, so it is the request's premise.
    """
    marks = holder.get(key)
    if marks is None:
        marks = holder[key] = {}
    token = object()
    marks[name] = token

    def holds():
        return holder.get(key) is marks

    def release():
        if marks.get(name) is token:
            del marks[name]

    return holds, release


class AsyncRunner:
    """Owns the epoch, its lock, and the worker pool."""

    def __init__(self, invalidate=None, workers=WORKERS,
                 thread_name_prefix="mpvtk-api"):
        #: Called with no arguments after every job, to wake the render loop.
        #: Settable so the browser can hand over a bound method built after
        #: the runner exists.
        self.invalidate = invalidate or (lambda: None)
        self._epoch = 0
        self._lock = threading.RLock()
        self._pool = ThreadPoolExecutor(
            max_workers=workers, thread_name_prefix=thread_name_prefix)

    def writing(self):
        """The lock every completion is applied under, for a writer on
        another thread: a ``with`` around several writes to a route keeps a
        completion from landing between them. Never around `build()`."""
        return self._lock

    # -- epoch -------------------------------------------------------------

    @property
    def epoch(self):
        """Current epoch. Read it on the loop thread and pass it down; do not
        re-read it inside a worker, which would be racing the navigation the
        value is meant to guard."""
        return self._epoch

    def bump(self):
        """Invalidate every in-flight result. Returns the new epoch."""
        with self._lock:
            self._epoch += 1
            return self._epoch

    # -- the pool ----------------------------------------------------------

    @property
    def pool(self):
        """The executor. Exposed because a few callers submit bare jobs that
        need no epoch guard (the cast compositor, a fire-and-forget client
        mutation), and because tests substitute a synchronous stand-in."""
        return self._pool

    @pool.setter
    def pool(self, value):
        self._pool = value

    def submit(self, fn):
        """Run ``fn()`` off the loop thread with no epoch guard and no
        callbacks. For work whose result nothing waits on."""
        return self._pool.submit(fn)

    def shutdown(self, wait=False, cancel_futures=True):
        self._pool.shutdown(wait=wait, cancel_futures=cancel_futures)

    # -- the main entry point ----------------------------------------------

    def run(self, work, on_done, epoch, on_error=None, always=None,
            premise=None):
        """Run ``work()`` off the loop thread; apply ``on_done(result)`` only
        if ``epoch`` still matches. See the module docstring for the full
        contract — every clause of it is load-bearing. An ``epoch`` of None
        is a completion that outlives navigation and checks for itself what
        is on screen (the sign-in form's).

        ``premise()``, when given, is what the request assumed about the
        screen besides the navigation -- the page size, the filter -- and
        a completion whose premise no longer holds does nothing: neither
        ``on_done`` nor ``on_error``. ``on_error`` is otherwise ungated on
        purpose (a route load's failure must survive navigation), so only
        a caller that states a premise opts in. ``always`` runs regardless,
        which is why it may only release what this request itself claimed
        (`claim`)."""
        def task():
            try:
                try:
                    result = work()
                except Exception as exc:
                    log.warning("async work failed", exc_info=True)
                    if on_error is None:
                        return
                    if premise is not None and not premise():
                        return
                    with self._lock:
                        try:
                            on_error(exc)
                        except Exception:
                            log.warning("async on_error failed", exc_info=True)
                    return
                with self._lock:
                    if epoch is not None and epoch != self._epoch:
                        return  # superseded by a newer navigation
                    if premise is not None and not premise():
                        return
                    try:
                        on_done(result)
                    except Exception:
                        log.warning("async on_done failed", exc_info=True)
            finally:
                if always is not None:
                    with self._lock:
                        try:
                            always()
                        except Exception:
                            log.warning("async always failed", exc_info=True)
                self.invalidate()

        try:
            self._pool.submit(task)
        except RuntimeError:
            # The pool is shut down -- the app is on its way out, or a test
            # harness closed it before a last render. Dropping the work is
            # right either way, but `always` still has to run: it is what
            # releases the caller's in-flight guard, and a guard left set
            # outlives the pool on the route dict.
            log.debug("pool is shut down; dropping async work")
            if always is not None:
                try:
                    always()
                except Exception:
                    log.warning("async always failed", exc_info=True)
