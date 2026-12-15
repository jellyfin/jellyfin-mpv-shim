"""A property write mpv refuses must not become a Python attribute.

Both backends absorb a refused write instead of reporting it, and what they
leave behind wins every later read of that property for the life of the
process:

* python-mpv's ``MPV.__setattr__`` catches ``AttributeError`` -- which is what
  a property this build does not have (``MPV_ERROR_PROPERTY_NOT_FOUND``) and
  one that is unavailable right now (``PropertyUnavailableError``) both raise
  -- and falls through to ``object.__setattr__``;
* python-mpv-jsonipc's sends ``set_property`` only for a name in the
  ``property-list`` it read at connect, and does ``object.__setattr__`` for
  anything else. Its half of the defect is the absent-property one only: a
  runtime property that exists but has no value is in that list, so the write
  goes out and errors instead.

``__getattr__`` is only consulted when normal lookup fails, so after that
neither backend ever reads that property from mpv again -- and a later
*successful* write does not clear it either (measured, python-mpv 1.0.8).

**Why this is not 84 patches.** The shim writes 84 property names through this
object and reads 14 of them back, and *which* of those a refusal reaches is a
property of the mpv the user has rather than of this tree. So the live sites
cannot be enumerated by reading them, which is the definition of a rule that
belongs in one place. #761 and #765 are the shipped instance (the resume
position, fixed at its site as well); ``set_osd_settings`` is the second,
where a ``try/except`` written for exactly this absence cannot fire because
the write it defends does not raise.

What the subclass does with a property write:

* a write mpv refuses **leaves no attribute behind**;
* it is **recorded and logged, and execution continues** -- in production and
  under test alike, identically. It never raises: 14 of those 84 writes have
  further statements after them inside the same ``try``, worst of all the
  picture-view/playback handoff at ``player_window.py:522`` with six, so a
  raise would make a test run take a path production never takes.

**It also owns the handle's end** (docs/mpv-backends.md section 8). Every
call that reaches mpv -- the backend's few `FUNNELS`, and the property write
above -- is counted in and out, and once the handle is *closed* each one
raises the backend's dead-mpv error (a member of player's ``_mpv_errors``)
without reaching mpv. It closes on mpv's "shutdown" event and in `close`,
and `close` -- which ``terminate()`` is -- frees the handle only after the
calls already inside have returned. Whoever holds the handle, the browser's
render loop included, holds this object, so no holder needs its own check:
on libmpv a call to a freed handle is a SIGSEGV and python-mpv does not
check.

The **assertion** is the suite's, not this module's:
``tests/integration/_harness.py``'s ``watch_refused_writes`` is registered for
every integration and e2e case without one opting in, and
``ALLOWED_REFUSED_WRITES`` beside it is the executable form of "this absence
is a decision somebody made".
"""
import functools
import logging
import threading
from collections import deque, namedtuple

log = logging.getLogger("mpv_guard")

#: How many refusals are kept. The count is exact; the records are a tail,
#: because a refused write on a per-item path would otherwise grow without
#: bound in a long session.
HISTORY = 16

#: What was refused. The value is kept for a reader with a debugger and is
#: deliberately **never logged or formatted into a message**:
#: ``http_header_fields`` carries this server's ``Authorization`` header, and
#: a refusal of it is exactly the case where somebody would want the log
#: (docs/auth-headers.md).
RefusedWrite = namedtuple("RefusedWrite", "name value error")

_classes = {}
_classes_lock = threading.Lock()

#: Every method of each backend that reaches mpv; the rest of each library,
#: python-mpv's `osd`/`raw`/`lazy` proxies included, goes through these.
#: `tests/test_mpv_guard.py` reads the installed libraries and fails on a
#: method that reaches mpv and is not here. A name a backend lacks is skipped.
FUNNELS = (
    # python-mpv: the ones that use `self.handle` or `self._event_handle`
    "_get_property", "_set_property", "command", "string_command",
    "command_async", "observe_property", "unobserve_property",
    "set_loglevel", "register_stream_protocol",
    # python-mpv-jsonipc: the rest of that library goes through `command`
    "bind_property_observer", "unbind_property_observer", "bind_key_press",
    # the integration fakes' key binding, which has no `command` under it
    "on_key_press",
)

#: python-mpv's calls on its *event client*, which the library frees on its
#: own event thread as soon as the "shutdown" event's callbacks return
#: (`MPV._loop`), long before `terminate()` frees the core. Measured against
#: a real libmpv after shutdown: `observe_property` aborts inside the call
#: (`client.c: Assertion '!ctx->destroying'`), `set_loglevel` at teardown.
EVENT_CLIENT = frozenset({"command_async", "observe_property",
                          "unobserve_property", "set_loglevel"})

#: How long `terminate()` waits for the calls already inside the backend
#: when nobody passes a bound, and how long "shutdown" does before it says so.
DRAIN_WAIT = 3.0

#: How long `close` waits for a free somebody else has begun: just past what
#: jsonipc's own takes against an mpv that ignores it (5 s, then 5 s more).
FREE_WAIT = 12.0


def _funnel(base, name, event_client):
    """``base.name`` counted in and out, and refused once the handle is
    closed. Looked up per call, so the base stays the implementation even
    when something patches it later (the integration suite does).

    The count covers the time inside the backend only, never a Python
    callback the backend later runs, so a drain on mpv's event thread
    cannot wait on itself."""
    @functools.wraps(getattr(base, name))
    def call(self, *args, **kwargs):
        _enter(self, event_client)
        try:
            return getattr(base, name)(self, *args, **kwargs)
        finally:
            _leave(self, event_client)
    return call


def _state(handle):
    """The handle's own lifecycle state. Read and written through
    ``__dict__``: on python-mpv a missing attribute is a property read, and
    on jsonipc ``__setattr__`` consults a property list. Created on first
    use for a handle built without ``__init__`` (``__new__`` in a test)."""
    d = handle.__dict__
    st = d.get("_jms_life")
    if st is None:
        st = d.setdefault("_jms_life", {
            "cond": threading.Condition(), "closed": False,
            "freeing": False, "freed": False, "ours": False,
            "in": 0, "in_ec": 0,
            "refuse_with": BrokenPipeError, "on_shutdown": None})
    return st


def _enter(handle, event_client):
    st = _state(handle)
    with st["cond"]:
        if st["closed"]:
            raise st["refuse_with"]("mpv was closed; nothing was sent")
        st["in"] += 1
        if event_client:
            st["in_ec"] += 1


def _leave(handle, event_client):
    st = _state(handle)
    with st["cond"]:
        st["in"] -= 1
        if event_client:
            st["in_ec"] -= 1
        st["cond"].notify_all()


def _drain(st, key, timeout):
    with st["cond"]:
        return st["cond"].wait_for(lambda: st[key] == 0, timeout)


def _write_libmpv(player, name, value):
    """python-mpv's own write, without its fallback.

    ``_set_property`` and the underscore-to-dash spelling are exactly what
    ``MPV.__setattr__`` does; only the ``except AttributeError`` around it is
    left out.

    Reaching into the library is the deliberate half. The alternative is to
    let it swallow the failure and then infer one from ``__dict__``, which
    cannot tell a refusal from a stand-in that stores its properties as
    ordinary attributes -- and ``FakeMPV`` is exactly that. Both names are
    pinned by ``tests/test_mpv_guard.py`` against the installed library, so
    the day either goes away is a failure here rather than a silent stop.
    """
    player._set_property(name.replace("_", "-"), value)


def _write_libmpv_public(player, name, value):
    """The fallback for a python-mpv without ``_set_property``: public API
    only, and refusals raised as ``AttributeError`` like the other writers.

    Same convention as ``_write_jsonipc``: a name outside ``property_list``
    is refused before anything is sent. A scalar goes through ``set``, which
    takes the same string path ``_set_property`` does for scalars. A list or
    dict goes through ``player[name] = value``, the library's only public
    structured write, which covers options only. The alternative, spelling a
    list in mpv's string syntax, has platform-specific separators. Through
    ``set`` mpv reports an unavailable property and a bad value as the same
    command error (-12), so here a bad value is a logged refusal rather
    than a ``TypeError``.
    """
    mpv_name = name.replace("_", "-")
    if mpv_name not in player.property_list:
        raise AttributeError(name)
    if isinstance(value, (list, tuple, set, dict)):
        player[mpv_name] = value
        return
    text = ("yes" if value else "no") if isinstance(value, bool) \
        else str(value)
    try:
        player.command("set", mpv_name, text)
    except SystemError as error:
        # A dead core is `ShutdownError`, a subclass: not a refusal.
        if type(error) is not SystemError:
            raise
        raise AttributeError(name, *error.args) from error


def _write_jsonipc(player, name, value):
    """python-mpv-jsonipc's own write, without its fallback.

    Its ``__setattr__`` asks whether the name is in the property list mpv
    reported at connect and quietly makes a Python attribute when it is not,
    so that absence check *is* the refusal.
    """
    if name not in player.properties:
        raise AttributeError(name)
    player.command("set_property", name.replace("_", "-"), value)


def _writer_for(base):
    """The write primitive for a backend class, or None if it brings one.

    The jsonipc test is ``bind_property_observer``, which is the same class
    capability ``mpv_events`` dispatches on -- one discriminator for the
    backend, rather than a second one that can disagree with it.
    """
    if hasattr(base, "_jms_write"):
        return None                       # a stand-in that models a refusal
    if hasattr(base, "bind_property_observer"):
        return _write_jsonipc
    if hasattr(base, "_set_property"):
        return _write_libmpv
    if hasattr(base, "option_info") and hasattr(base, "command"):
        # A python-mpv that renamed the private write: carry on through
        # the public API rather than fail to build a player at all.
        # `option_info`, not `property_list`: that one is an mpv property
        # read through the instance's __getattr__, invisible on the class.
        log.warning("python-mpv has no _set_property; mpv_guard is using "
                    "its public fallback")
        return _write_libmpv_public
    raise TypeError(
        "%s is neither backend and models no write of its own" % (base,))


def guarded(base):
    """The guarded subclass of ``base``: one class per base, built once.

    Cached because ``_init_mpv`` runs again on every mpv re-creation (an
    idle-quit then a cast, ``set_browse_window``, ``force_window``), and a
    fresh class per instance would leak one each time -- and would put the
    recorded refusals somewhere the next instance cannot see.
    """
    if not isinstance(base, type):
        # Not subclassable, so there is nothing to guard. Two unit modules
        # patch `mpv.MPV` with a Mock whose `side_effect` is a factory, to
        # drive the option-retry loop in `_construct_mpv` without a real
        # window; requiring a class there would mean a stand-in shaped by
        # this module rather than by the retry it tests. The real backends
        # are classes, and `tests/test_mpv_guard.py` asserts that of the
        # installed libraries so this branch cannot become the production
        # path in silence.
        return base
    with _classes_lock:
        cls = _classes.get(base)
        if cls is None:
            cls = _make(base)
            _classes[base] = cls
        return cls


def _make(base):
    writer = _writer_for(base)
    # On the class rather than on instances, because mpv is torn down and
    # re-created inside a single test and a counter on the instance goes away
    # with the instance whose failures it recorded.
    refusals = deque(maxlen=HISTORY)
    count = [0]
    record_lock = threading.Lock()

    # jsonipc's terminate is what stops mpv and fails its pending replies,
    # and it frees no memory, so a drain that times out frees anyway.
    free_on_timeout = hasattr(base, "bind_property_observer")

    class GuardedMPV(base):
        """``base`` whose refused writes leave nothing, and whose end is
        `close` (see the module docstring)."""

        def __init__(self, *args, **kwargs):
            # Before the base's __init__: python-mpv's already calls funnels.
            _state(self)
            super().__init__(*args, **kwargs)
            listen = getattr(type(self), "event_callback", None)
            if listen is not None:
                try:
                    listen(self, "shutdown")(
                        functools.partial(_on_shutdown_event, self))
                except Exception:
                    # python-mpv refuses a registration on a core already
                    # down -- which is closed.
                    mark_closed(self)

        _jms_armed = False
        _jms_passthrough = frozenset()
        #: Read by the suite's hook through the instance; shared by every
        #: instance of this class, which is what makes it survive a
        #: re-creation mid-test.
        _jms_refusals = refusals
        #: The same counter `failed_writes` returns, reachable **without an
        #: instance**. `failed_writes` is a property, so reading it off the
        #: class hands back the descriptor -- a truthy object that arithmetic
        #: then fails on. The suite's window is a question about the class
        #: (a case can hold three players of three classes), so it needs to
        #: ask one it has no live instance of.
        _jms_count = count

        def __setattr__(self, name, value):
            if (not self._jms_armed
                    or name.startswith("_")
                    or name == "handle"
                    or name in self._jms_passthrough):
                # Not a property write, or not ours yet: the backend's own
                # semantics, unchanged. Everything either library assigns to
                # itself travels this way -- python-mpv's `osd`/`raw`/`lazy`
                # proxies, jsonipc's `observer_id` counter -- which is what
                # `arm` snapshots.
                super().__setattr__(name, value)
                return
            _enter(self, False)
            try:
                self._jms_write(name, value)
            except AttributeError as error:
                # Exactly what the two backends catch, and nothing more: a
                # bad *value* is a `TypeError` and a dead core is a
                # `SystemError` (`mpv.ShutdownError`), neither of which is a
                # refusal, and both still reach the caller.
                self._jms_record(name, value, error)
            finally:
                _leave(self, False)

        if writer is not None:
            def _jms_write(self, name, value):
                writer(self, name, value)

        def _jms_record(self, name, value, error):
            with record_lock:
                count[0] += 1
                refusals.append(RefusedWrite(name, value, error))
            # The name and the KIND of error, never the value and never the
            # exception itself: libmpv puts the value in its args
            # (`(msg, -10, (handle, b'http-header-fields', b'Authorization:
            # MediaBrowser Token="..."'))`), so logging the error is logging
            # the token. See RefusedWrite.
            detail = type(error).__name__
            code = next((a for a in error.args if isinstance(a, int)), None)
            if code is not None:
                detail = "%s %d" % (detail, code)
            log.warning("mpv would not accept the property %r (%s). Nothing "
                        "was written and nothing was left behind.",
                        name, detail)

        @property
        def failed_writes(self):
            """How many writes this mpv refused. Exact, unlike the tail."""
            return count[0]

        @property
        def last_failed_write(self):
            return refusals[-1] if refusals else None

        def terminate(self, *args, **kwargs):
            """`close`, with the default bound. The libraries call this
            themselves too (python-mpv's ``__del__``, jsonipc's socket
            closing), and every one of them goes through the drain. One that
            finds a free under way returns at once: jsonipc's is its reader
            thread, which the free is joining. So does one after
            `only_close_frees`."""
            if _state(self)["ours"]:
                return
            _close(self, DRAIN_WAIT, free_on_timeout, base.terminate,
                   args, kwargs)

        def _jms_close(self, timeout):
            return _close(self, timeout, free_on_timeout, base.terminate,
                          (), {}, wait=True)

    for name in FUNNELS:
        orig = getattr(base, name, None)
        if callable(orig) and not isinstance(orig, type):
            setattr(GuardedMPV, name, _funnel(base, name,
                                              name in EVENT_CLIENT))

    GuardedMPV.__name__ = "Guarded" + base.__name__
    GuardedMPV.__qualname__ = GuardedMPV.__name__
    return GuardedMPV


def _on_shutdown_event(handle, *_event):
    """mpv's "shutdown": the handle is closed from here. Registered by the
    guard's ``__init__``, so on python-mpv, which keeps a list, it runs ahead
    of every handler the shim registers. jsonipc keeps a set and promises no
    order; none of the shim's "shutdown" handlers sends mpv anything, so
    there it does not matter which is first
    (`test_mpv_lifecycle.ShutdownHandlersSendNothingTest`).

    The player's hook (`on_shutdown`) closes the handle and marks mpv dead
    in one step under its lifecycle lock -- closed first and dead later
    would let a refused call win `_handle_mpv_disconnect`'s flip and run
    the lost-connection path for a window the user closed. Without a hook
    (mid-build, nothing published yet) it only closes.

    On python-mpv the event client is freed when this event's callbacks
    return, so a last one waits for the calls already using it. Registered
    from here, because the library walks its live list: it then runs after
    the player's and the browser's handlers, which a stuck call must not
    keep from noticing that the window closed. jsonipc frees nothing there."""
    st = _state(handle)
    hook = st["on_shutdown"]
    if hook is None:
        mark_closed(handle)
        # Asked again: the publish installs its hook and then looks whether
        # the handle is closed, so one of the two always sees the other.
        hook = st["on_shutdown"]
    if hook is not None:
        try:
            hook()
        except Exception:
            log.warning("the shutdown hook raised", exc_info=True)
    mark_closed(handle)
    if hasattr(type(handle), "register_event_callback"):
        handle.register_event_callback(
            functools.partial(_wait_for_event_client, handle))


def _wait_for_event_client(handle, *_event):
    """No limit: returning frees the event client under the call still in
    it. What a call stuck for good costs is this mpv's memory until exit."""
    st = _state(handle)
    if not _drain(st, "in_ec", DRAIN_WAIT):
        log.warning("a call on mpv's event client is still running %.0fs "
                    "after shutdown; python-mpv frees that client when it "
                    "returns", DRAIN_WAIT)
        _drain(st, "in_ec", None)


def _close(handle, timeout, free_on_timeout, free, args, kwargs, wait=False):
    """The one close. ``wait`` is for a caller that acts on "freed": when
    somebody else is freeing already, it waits for them to finish."""
    st = _state(handle)
    mark_closed(handle)
    with st["cond"]:
        st["cond"].wait_for(lambda: st["freeing"] or st["in"] == 0, timeout)
        drained = st["in"] == 0
        if st["freeing"]:
            if wait and not st["cond"].wait_for(lambda: st["freed"],
                                                FREE_WAIT):
                log.warning("mpv was still being freed %.0fs later",
                            FREE_WAIT)
            return st["freed"]
        if not drained and not free_on_timeout:
            log.warning("a call was still inside mpv %.1fs after it was "
                        "closed; not freeing the handle, which the process "
                        "exit will", timeout)
            return False
        st["freeing"] = True
    if not drained:
        log.warning("a call was still inside mpv %.1fs after it was closed; "
                    "terminating anyway", timeout)
    try:
        free(handle, *args, **kwargs)
    finally:
        with st["cond"]:
            st["freed"] = True
            st["cond"].notify_all()
    return True


def close(handle, timeout=DRAIN_WAIT):
    """Refuse every call from now on, wait up to ``timeout`` for the calls
    already inside mpv, then free the handle. Returns whether it was freed:
    on libmpv a drain that times out leaves the free to the process exit,
    because freeing under a call is the SIGSEGV this exists to prevent. Two
    closers: the second waits for the first's free, up to `FREE_WAIT`.
    Idempotent. An unguarded handle is just terminated."""
    if not hasattr(type(handle), "_jms_armed"):
        handle.terminate()
        return True
    return handle._jms_close(timeout)


def only_close_frees(handle):
    """From here a library's own ``terminate()`` does nothing, and the
    caller owes the `close`. For quitting an external mpv and giving it time:
    mpv drops its socket as it begins to quit, and jsonipc's answer to that
    is to terminate the process, scripts' shutdown work and all."""
    if hasattr(type(handle), "_jms_armed"):
        _state(handle)["ours"] = True


def mark_closed(handle):
    """From here every call on ``handle`` is refused. Idempotent; a no-op
    on an unguarded handle."""
    if hasattr(type(handle), "_jms_armed"):
        st = _state(handle)
        with st["cond"]:
            st["closed"] = True


def is_closed(handle):
    return (hasattr(type(handle), "_jms_armed")
            and _state(handle)["closed"])


def on_shutdown(handle, hook):
    """The player's half of mpv's "shutdown" event (`_on_shutdown_event`):
    ``hook()`` must close the handle itself. None removes it."""
    if hasattr(type(handle), "_jms_armed"):
        _state(handle)["on_shutdown"] = hook


def arm(player, passthrough=None, refuse_with=None):
    """Start guarding this player's property writes.

    **After construction has returned**, because both libraries assign their
    own bookkeeping through ``__setattr__`` on the way up and some of it is a
    plain Python attribute: python-mpv's ``osd``, ``raw``, ``lazy``,
    ``strict``, ``file_local``, ``overlays``, ``overlay_ids`` and
    ``mpv_version_tuple``; jsonipc's ``properties``, ``observer_id`` and
    ``keybind_id`` -- and jsonipc keeps assigning the last two, once per
    observer and per key binding, for the life of the object. So the names
    already on the object when it is handed over are the library's, and a
    later write to one of them is not a property write at all.

    ``passthrough`` overrides that snapshot. A stand-in that stores its
    properties as ordinary attributes declares its own instead, as a class
    attribute ``_jms_own_names``: for ``FakeMPV`` the snapshot would be every
    property it models, which is precisely the set a test injects an absence
    into, and production re-arms the mpv it re-creates without knowing.
    """
    if not hasattr(type(player), "_jms_armed"):
        return                      # unguarded -- see `guarded`
    if refuse_with is not None:
        # Must be in player's `_mpv_errors`, and never an AttributeError,
        # which the write path would record as a refused write.
        _state(player)["refuse_with"] = refuse_with
    if passthrough is None:
        # Off the class: on an instance this is a property read.
        passthrough = getattr(type(player), "_jms_own_names", None)
    if passthrough is None:
        passthrough = player.__dict__
    player._jms_passthrough = frozenset(passthrough)
    player._jms_armed = True


def refusals(player):
    """Every refusal this player's class has recorded, oldest first."""
    return tuple(getattr(player, "_jms_refusals", ()))


def refusals_since(player, mark):
    """The refusals recorded since ``mark``, a count from ``refused_count``.

    The record is shared by every instance of the class and therefore by
    every test in the process, so "what was refused" is only ever a question
    about a window. Asking it any other way is how one case fails for the
    refusal of the case before it. Only the last ``HISTORY`` are kept, so
    this is what is still *known* about that window; the count is the exact
    answer to whether there were any.
    """
    new = refused_count(player) - mark
    if new < 0:
        # The counter cannot go backwards for one guarded class, so a
        # negative window means the mark and the player are not the same
        # class -- a stand-in rebuilt from a re-imported module has a fresh
        # class-level counter starting at zero. Returning () there would
        # report "nothing was refused" for a window in which everything was,
        # which is the "tests that cannot fail" shape this hook exists to
        # avoid. Loud instead.
        raise AssertionError(
            "refused_count went backwards (%d now, mark was %d): the mark and "
            "this player belong to different guarded classes, so every "
            "refusal in this window would have been dropped silently"
            % (refused_count(player), mark))
    if new == 0:
        return ()
    return refusals(player)[-new:]


def refused_count(player):
    """How many writes were refused, which is exact where `refusals` is a tail.

    Takes a guarded **class** as readily as an instance, because the record
    is class level and the suite's window is asked per class -- including of
    classes it holds no live player of. `_jms_count` is checked before
    `failed_writes` for exactly that: the property yields the descriptor when
    read off the class, which is truthy and is not a number.

    Zero for anything unguarded, so a caller does not have to ask first: a
    stand-in nobody wrapped has no failures to report rather than an error.
    """
    counter = getattr(player, "_jms_count", None)
    if counter is not None:
        return counter[0]
    return getattr(player, "failed_writes", 0)


def guarded_classes():
    """Every guarded class built so far, newest last.

    The registry is process-wide and `guarded` caches one class per base, so
    this is the complete set of places a refusal can have been recorded --
    which is what lets a caller ask about a class it saw only in the middle
    of a test and no longer holds.
    """
    with _classes_lock:
        return tuple(_classes.values())
