"""One sign-in at a time, and which one still counts.

A sign-in is mostly one network call nothing can interrupt, so it outlives
the form that started it, the profile it was for and the user's patience.
Owner (2026-12-12): "lock the form to a user cannot complete a new sign-in
while another is pending? Make sure it uses a sane timeout".

`SignInSlot` is that lock. It lives on the ``ClientManager`` and not on the
form, so closing and reopening the form does not get round it, and the command
line uses the same one. `Attempt` is what an entrance carries from the press
to the write; nothing an attempt gets back from the server is written unless
`SignInSlot.commit` says it is still the current one.
"""

import logging
import threading

log = logging.getLogger("sign_in")

#: Seconds from the press (or from a Quick Connect's approval) to giving up.
LIMIT_SECS = 30

#: Why an attempt is over without having been written.
CANCELLED = "cancelled"
TIMED_OUT = "timed_out"
REPLACED = "replaced"

#: What an attempt is for. A Local Address save takes the slot too, so it and
#: a sign-in cannot both be rewriting one login.
SIGN_IN = "sign_in"
ADDRESS = "address"


class Attempt:
    """One sign-in, from the press to the write."""

    def __init__(self, profile=None, kind=SIGN_IN, server="", username=""):
        #: The local profile it is for. Recorded once, here: a login finishes
        #: long after a profile switch can have happened.
        self.profile = profile
        self.kind = kind
        #: What was typed, for a form that is opened while this is pending.
        self.server = server
        self.username = username
        #: Why it no longer counts, or None.
        self.reason = None
        self.committed = False
        #: The request the server can accept has gone out (`sending`).
        self.sent = False
        self._timer = None


class SignInSlot:
    def __init__(self, limit=LIMIT_SECS):
        self.limit = limit
        #: Called when the slot is taken or freed, from whatever thread did
        #: it, so a form can repaint. Set by the GUI.
        self.on_change = lambda: None
        # A leaf lock: nothing is called with it held.
        self._cond = threading.Condition()
        self._holder = None
        # A Quick Connect showing its code. It can do that for minutes, so it
        # does not hold the slot, and the next sign-in replaces it.
        self._waiting = None

    def begin(self, attempt, waiting=False):
        """Take the slot, or with ``waiting`` only register. Returns the
        attempt, or None while another one holds the slot."""
        with self._cond:
            if self._holder is not None:
                return None
            if attempt.kind == SIGN_IN and self._waiting is not None:
                self._waiting.reason = REPLACED
                self._waiting = None
            if waiting:
                self._waiting = attempt
            else:
                self._holder = attempt
                self._start_limit(attempt)
        self._changed()
        return attempt

    def approve(self, attempt):
        """A waiting Quick Connect was approved: it is a sign-in like any
        other now. Waits its turn behind whatever holds the slot, inside its
        own limit. Returns whether it still counts."""
        with self._cond:
            if attempt.reason is None:
                self._start_limit(attempt)
            while attempt.reason is None and self._holder is not None:
                self._cond.wait()
            if attempt.reason is not None:
                return False
            self._waiting = None
            self._holder = attempt
        self._changed()
        return True

    def commit(self, attempt):
        """Asked once, immediately before the first write: does this attempt
        still count? From a True on it is done. The slot is free and neither
        the limit nor a cancel undoes it. Announces nothing: the caller holds
        its own lock, and says so with `finish` once it has let go."""
        with self._cond:
            if attempt.reason is not None:
                return False
            attempt.committed = True
            self._release(attempt)
        return True

    def sending(self, attempt):
        """Asked immediately before the request the server can accept. False:
        it was given up on, send nothing.

        From a True on the slot is held until the answer is in and dealt with
        (`finish`), also when nobody waits for it any more. Every token a
        server issues cancels the last one, so with two requests out there is
        no telling which token is the good one."""
        with self._cond:
            if attempt.reason is not None:
                return False
            attempt.sent = True
            return True

    def cancel(self, attempt, reason=CANCELLED):
        with self._cond:
            if attempt.committed or attempt.reason is not None:
                return
            attempt.reason = reason
            if not attempt.sent:
                self._release(attempt)
            elif attempt._timer is not None:
                attempt._timer.cancel()
        self._changed()

    def finish(self, attempt):
        """The entrance is done with it, however it went."""
        with self._cond:
            if not (self._release(attempt) or attempt.committed):
                return
        self._changed()

    def pending(self):
        """The sign-in somebody is waiting for, or None. One that was given
        up on can still hold the slot: then this is None and `begin` refuses."""
        with self._cond:
            holder = self._holder
        return (holder if holder and holder.kind == SIGN_IN
                and holder.reason is None else None)

    def busy(self):
        """Whether `begin` would refuse right now."""
        with self._cond:
            return self._holder is not None

    # -- under the lock ----------------------------------------------------

    def _start_limit(self, attempt):
        timer = threading.Timer(self.limit, self._expire, args=(attempt,))
        timer.daemon = True
        attempt._timer = timer
        timer.start()

    def _release(self, attempt):
        if attempt._timer is not None:
            attempt._timer.cancel()
        held = attempt in (self._holder, self._waiting)
        if self._holder is attempt:
            self._holder = None
        if self._waiting is attempt:
            self._waiting = None
        self._cond.notify_all()
        return held

    # -- outside it --------------------------------------------------------

    def _expire(self, attempt):
        log.warning("The sign-in to %s took longer than %d seconds.",
                    attempt.server or "the server", self.limit)
        self.cancel(attempt, TIMED_OUT)

    def _changed(self):
        try:
            self.on_change()
        except Exception:
            log.debug("sign-in change notification failed", exc_info=True)
