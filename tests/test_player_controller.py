"""``PlayerGateway`` — the browser's boundary to everything else.

Step 4 of ``docs/archive/ARCHITECTURE_TARGET.md`` §3, and a hard prerequisite for
steps 5+. Coverage put ``ui.py`` at **41.6%**, the lowest of any module the
refactor touches, and this class is most of it: 99 methods, and the ones
with the least coverage are ``_connect``, ``on_mpv_recreated``,
``login_servers`` and ``switch_user`` — startup, teardown and recovery,
which is precisely what hand-testing does not reach.

The inversion matters. ``app.py`` — the god object being decomposed — sits
at 88%. The *seam it is being decomposed across* was the untested part. That
is the wrong way round, and this file is the correction.

**The shape of the class is what makes it testable in bulk.** Almost every
method is: lazily import a singleton, delegate one call, catch ``Exception``,
return a documented fallback. The lazy import is not an accident — it keeps
``mpvtk_browser`` importable without ``player.py`` — and it is also the seam
that lets a test substitute the singleton with no patching machinery.

So the coverage here is deliberately two-layered:

* :class:`TestEveryGuardedMethodSwallows` sweeps the whole class and proves
  the *contract* holds uniformly — a failing collaborator never propagates
  out of a guarded method. That is the property step 5's ``PlayerGateway``
  must preserve, and it is checked for all 40 guarded methods rather than
  the handful someone thought to write out.
* The rest are behavioural, for the methods that do real work rather than
  delegate: the offline watched queue, the refusal semantics, the
  three-way return of ``switch_user``.
"""

# Run as a script, this is what puts the repo root on sys.path -- without
# it `jellyfin_mpv_shim` resolves to whatever is pip-installed. A no-op
# under `discover`; tests/test_module_paths.py is the guard.
if __name__ == "__main__":
    import os
    import sys

    sys.path.insert(0, os.path.dirname(
        os.path.dirname(os.path.abspath(__file__))))

import inspect
import sys
import types
import unittest
from unittest import mock

sys.argv = [sys.argv[0]]      # importing the shim reaches args.get_args()

from jellyfin_mpv_shim.sync.db import ANY_SERVER  # noqa: E402
from jellyfin_mpv_shim.mpvtk_browser import gateway as gw_mod  # noqa: E402
from jellyfin_mpv_shim.mpvtk_browser.gateway import deps as gw_deps  # noqa: E402

CTL = gw_mod.PlayerGateway


class Boom(Exception):
    """What a broken collaborator raises."""


class _BrokenClients(dict):
    """``clientManager.clients``: present, but every client in it is broken.

    ``.get()`` answers for any uuid so the sweep reaches the code *past* the
    "no server" early return, which is where the try blocks are.
    """

    def get(self, *_a, **_k):
        return BrokenService()


class BrokenService:
    """Reachable, but every *operation* fails.

    The first version of this raised on attribute access too, and twelve
    methods "failed" the sweep as a result. That was the fake being wrong,
    not the code: ``syncManager.db`` and ``clientManager.clients`` are plain
    data attributes that cannot raise in production, and several methods
    read them *outside* their try block precisely because of that. Worse,
    raising a non-``AttributeError`` from ``__getattr__`` defeats
    ``getattr(obj, "db", None)``, which is the idiom four of them use.

    So the realistic model — and the one that actually exercises the guards
    rather than short-circuiting before them — is: attribute traversal
    succeeds, calls fail. That models mpv gone, the server unreachable, the
    catalog closed, the user store corrupt.
    """

    #: Attributes that must answer with real containers, because callers
    #: treat them as data rather than as API surface.
    _CONTAINERS = {
        "clients": _BrokenClients,
        "credentials": list,
    }

    def __getattr__(self, name):
        if name.startswith("__"):
            raise AttributeError(name)
        factory = self._CONTAINERS.get(name)
        if factory is not None:
            return factory()
        # Everything else is traversable and callable — so `db.list()` gets
        # as far as the call before failing, inside the try that expects it.
        return BrokenService()

    def __call__(self, *a, **k):
        raise Boom("call")

    def __iter__(self):
        # A list-shaped attribute (mpv's chapter_list, a track list) reads as
        # empty rather than exploding: `for ch in playerManager._player
        # .chapter_list or []` sits OUTSIDE its try, correctly, because in
        # production that attribute is a list or None and cannot raise.
        return iter(())


def _dummy_args(fn):
    """Plausible arguments for a method we only intend to fail.

    Values barely matter — the collaborator fails on first call — so this
    mostly needs to satisfy arity. The one distinction worth making is a
    parameter that is obviously a callback: handing it a string produces a
    ``TypeError`` from the method's own body, which would look like a
    contract failure while actually being this helper's fault.
    """
    sig = inspect.signature(fn)
    args = []
    for name, param in sig.parameters.items():
        if name == "self":
            continue
        if param.kind in (param.VAR_POSITIONAL, param.VAR_KEYWORD):
            continue
        if param.default is not param.empty:
            continue
        if name in ("fn", "cb", "callback", "func") or name.startswith("on_"):
            args.append(lambda *a, **k: None)
        else:
            args.append("x")
    return args


#: Methods the sweep must not call, because they reach OUTSIDE the process
#: and no injected stand-in intercepts them. Learned the hard way: an
#: earlier version of this sweep called ``open_config_folder``, which does
#: ``subprocess.Popen(["xdg-open", path])`` — and duly opened a file manager
#: window on the developer's desktop mid-test-run.
#:
#: Each still deserves a test; they just need one that stubs the specific
#: outside call, which is a different exercise from this sweep.
SIDE_EFFECTING = {
    "open_config_folder",   # spawns a file manager (xdg-open / open / startfile)
    "open_url",             # spawns a browser (webbrowser.open)
    "copy_text",            # writes into the real config dir, drives the clipboard
}


def _controller_methods():
    """(guarded, side_effecting_names) parsed from the source.

    Read from the AST rather than listed by hand, so a method added without
    a test is swept automatically — the same discipline
    ``test_mpvtk_ui_wiring.py`` uses for the callback wiring.
    """
    import ast
    import os

    # Every module in the gateway package, not inspect.getsource(gw_mod):
    # the gateway is a package now, and getsource on a package returns only
    # __init__.py -- which defines PlayerGateway with an EMPTY body, so the
    # sweep silently covered nothing. test_there_are_guarded_methods_to_sweep
    # is the floor that caught exactly that.
    pkg = os.path.dirname(inspect.getfile(gw_mod))
    members = []
    for name in sorted(os.listdir(pkg)):
        if not name.endswith(".py"):
            continue
        with open(os.path.join(pkg, name), encoding="utf-8") as fh:
            tree = ast.parse(fh.read(), filename=name)
        for cls in tree.body:
            if isinstance(cls, ast.ClassDef):
                members.extend(cls.body)

    guarded, defined, rethrowing = [], set(), []
    for fn in members:
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        defined.add(fn.name)
        if fn.name in SIDE_EFFECTING:
            continue
        if not any(isinstance(n, ast.Try) for n in ast.walk(fn)):
            continue
        if _rethrows(fn):
            # Catches to LOG and then re-raises. That is a different
            # contract -- the caller is expected to see the failure -- so it
            # does not belong in the swallow sweep.
            rethrowing.append(fn.name)
        else:
            guarded.append(fn.name)
    return guarded, defined, rethrowing


def _rethrows(fn):
    """Does every ``except`` in this function end by re-raising?"""
    import ast

    handlers = [h for n in ast.walk(fn) if isinstance(n, ast.Try)
                for h in n.handlers]
    if not handlers:
        return False
    return all(any(isinstance(s, ast.Raise) for s in ast.walk(h))
               for h in handlers)


def _guarded_methods():
    return _controller_methods()[0]


class _Sandbox:
    """Swap every collaborator for a raising stand-in, and put them back.

    playerManager / userManager / syncManager are imported lazily inside the
    methods, so they are patched on their own modules; clientManager is a
    module global of ui.py.
    """

    TARGETS = (
        ("jellyfin_mpv_shim.player", "playerManager"),
        ("jellyfin_mpv_shim.users", "userManager"),
        ("jellyfin_mpv_shim.sync.manager", "syncManager"),
        ("jellyfin_mpv_shim.clients", "clientManager"),
        ("jellyfin_mpv_shim.event_handler", "eventHandler"),
    )

    def __enter__(self):
        import importlib

        self._saved = []
        for mod_name, attr in self.TARGETS:
            module = importlib.import_module(mod_name)
            self._saved.append((module, attr, getattr(module, attr, None)))
            setattr(module, attr, BrokenService())
        # gateway/deps.py binds clientManager at import time, so that global has
        # to be replaced too or the sweep tests the real one.
        self._ui_saved = gw_deps.clientManager
        gw_deps.clientManager = BrokenService()
        return self

    def __exit__(self, *exc):
        for module, attr, original in self._saved:
            if original is not None:
                setattr(module, attr, original)
        gw_deps.clientManager = self._ui_saved
        return False


class TestEveryGuardedMethodSwallows(unittest.TestCase):
    """A guarded method must never propagate a collaborator's failure.

    Every one of these runs on the browser's loop thread or its worker pool.
    On the loop thread an escape kills the render loop; on a pool worker it
    kills the worker silently. Neither has a caller in a position to recover,
    which is why the class catches at all — this proves it actually does,
    everywhere, rather than in the places someone remembered.
    """

    def test_there_are_guarded_methods_to_sweep(self):
        # Guards the guard: if the AST walk stops finding anything (a rename,
        # a class restructure), the sweep below would pass by testing nothing
        # at all. A floor, not a target -- it should rise, never fall.
        self.assertGreaterEqual(len(_guarded_methods()), 35)

    def test_the_exclusion_list_is_not_stale(self):
        """Every name in SIDE_EFFECTING must still exist.

        A renamed or deleted method would otherwise leave a silent hole: the
        sweep would skip nothing, and nobody would notice that the reason
        for the exclusion had gone away.
        """
        _guarded, defined, _rethrow = _controller_methods()
        self.assertEqual(
            SIDE_EFFECTING - defined, set(),
            "SIDE_EFFECTING names methods that no longer exist; remove them "
            "so the sweep covers what it should")

    def test_no_guarded_method_propagates(self):
        escaped = []
        with _Sandbox():
            for name in _guarded_methods():
                fn = getattr(CTL, name, None)
                if fn is None or not callable(fn):
                    continue
                ctl = CTL()
                bound = getattr(ctl, name)
                try:
                    bound(*_dummy_args(fn))
                except Boom:
                    escaped.append("%s: the collaborator's error escaped"
                                   % name)
                except (TypeError, AttributeError) as exc:
                    # Not the contract under test, but a real signal: the
                    # sweep could not call it, so it is NOT being covered.
                    escaped.append("%s: could not be exercised (%s: %s)"
                                   % (name, type(exc).__name__, exc))
                except Exception as exc:            # noqa: BLE001
                    escaped.append("%s: raised %r instead of returning a "
                                   "fallback" % (name, exc))
        self.assertEqual(
            escaped, [],
            "Guarded methods must turn a broken collaborator into their "
            "documented fallback:\n  " + "\n  ".join(escaped))


class TestOfflineWatchedQueue(unittest.TestCase):
    """``set_watched`` with no server writes to the sync catalog.

    Returning silently left the UI showing an optimistic tick that reverted
    on the next reload and never reached the server.
    """

    class FakeDB:
        #: Every row this fake holds belongs to one Jellyfin server. One is
        #: enough here: the cross-server cases need a catalog that can hold
        #: two, and they have one in tests/test_offline_actor_e2e.py.
        SERVER_ID = "SRV"

        def __init__(self, complete=(), rows=()):
            self._complete = set(complete)
            self._rows = list(rows)
            self.playstate = []
            self.deliberate = []
            self.userdata = []

        def is_complete(self, item_id, *, server_id):
            # Required, as the real one is: a default here would let a
            # caller that forgot the scope pass against the double and fail
            # in production. `ANY_SERVER` answers for every row; `None`
            # names a login that resolves to nothing and answers for none.
            if server_id is ANY_SERVER:
                return item_id in self._complete
            return (item_id in self._complete
                    and server_id == self.SERVER_ID)

        def list(self, status=None, series_id=None, strict=False, *,
                 server_id=None):
            return self._rows

        def upsert_playstate(self, item_id, *, actor, position_ticks=None,
                             played=False, deliberate=False):
            # The real one refuses anything but a `sync` row, so a fake that
            # accepted everything would let a refusal look like a queue.
            from jellyfin_mpv_shim.sync.db import filing_state
            state, key = filing_state(self.SERVER_ID, actor)
            if state != "sync":
                return False
            self.playstate.append((key, item_id, played))
            self.deliberate.append(deliberate)
            return True

        def update_userdata(self, item_id, played=False, *, actor,
                            position_ticks=None, allow_retreat=False):
            # `actor` defaultless, as the real one is, and for the same reason
            # `is_complete`'s scope is: a caller that forgot who the mark
            # belongs to would pass here and file it under nobody in
            # production. It is recorded rather than ignored, because the
            # writer this class is here to watch is the one that picks it.
            self.userdata.append((item_id, played, actor))

        # Modelled rather than stubbed: the real one is the fan-out this
        # class is largely about, and a stand-in that answered with the id
        # it was handed would make every series test below pass on an app
        # that had stopped fanning out at all.
        #
        # It answers with each row's CONTENT server, and that half matters
        # as much as the fan-out. This used to echo its second argument
        # back, which stayed arity-compatible when the parameter became a
        # scope and was quietly wrong -- the caller then resolved to nobody
        # and the mark went nowhere. A signature change disciplines call
        # sites; it cannot discipline a double that agrees with whatever it
        # is handed.
        def watched_targets(self, item_id, *, server_id=ANY_SERVER):
            if not item_id or (server_id is not ANY_SERVER
                               and server_id != self.SERVER_ID):
                return []
            if self.is_complete(item_id, server_id=server_id):
                return [(item_id, self.SERVER_ID)]
            return [(r["item_id"], self.SERVER_ID)
                    for r in self.list()
                    if item_id in (r["series_id"], r["season_id"])]

        def set_watched(self, item_id, played, *, actor):
            self.userdata.append((item_id, played, actor))
            return True

    #: The login these tests browse as, and the person behind it.
    LOGIN, USER_ID = "s1", "U1"

    def _with_db(self, db):
        import jellyfin_mpv_shim.sync.manager as manager_mod
        from jellyfin_mpv_shim.users import userManager

        # A REAL SyncManager over the fake catalog. `actor_of` used to be
        # modelled here and answered with a person whatever it was handed,
        # which is how three findings in the 2026-09-12 round got past a
        # green suite -- so the resolver runs for real and is fed only
        # credentials this machine could plausibly have saved.
        for attr, value in (
                ("users", [{"id": "local", "credentials": [
                    {"uuid": self.LOGIN, "Id": db.SERVER_ID,
                     "UserId": self.USER_ID}]}]),
                ("active_id", "local")):
            patch = mock.patch.object(userManager, attr, value)
            self.addCleanup(patch.stop)
            patch.start()
        mgr = manager_mod.SyncManager.__new__(manager_mod.SyncManager)
        mgr.db = db
        patch = mock.patch.object(manager_mod, "syncManager", mgr)
        self.addCleanup(patch.stop)
        patch.start()

    def _offline(self):
        original = gw_deps.clientManager
        gw_deps.clientManager = types.SimpleNamespace(clients={})
        self.addCleanup(setattr, gw_deps, "clientManager", original)

    def test_a_downloaded_item_is_queued_and_marked(self):
        db = self.FakeDB(complete={"m1"})
        self._with_db(db)
        self._offline()
        self.assertTrue(CTL().set_watched("s1", "m1", True))
        self.assertEqual(db.playstate,
                         [((db.SERVER_ID, self.USER_ID), "m1", True)],
                         "queued against the wrong person")
        # userdata too: the overlay and the watched-based delete read that,
        # not the pending queue, so without it the mark is invisible. Under the
        # same actor as the queued entry, which is what makes the two agree
        # about whose viewing this is.
        self.assertEqual(db.userdata,
                         [("m1", True, (db.SERVER_ID, self.USER_ID))])

    def test_a_series_fans_out_to_its_downloaded_episodes(self):
        db = self.FakeDB(rows=[
            {"item_id": "e1", "series_id": "sh1", "season_id": None},
            {"item_id": "e2", "series_id": "sh1", "season_id": None},
            {"item_id": "other", "series_id": "sh2", "season_id": None},
        ])
        self._with_db(db)
        self._offline()
        self.assertTrue(CTL().set_watched(self.LOGIN, "sh1", True))
        self.assertEqual([i for _s, i, _p in db.playstate], ["e1", "e2"])
        self.assertEqual([a for a, _i, _p in db.playstate],
                         [(db.SERVER_ID, self.USER_ID)] * 2,
                         "a fan-out must file every leaf under one person")

    def test_unwatching_offline_is_queued_as_a_deliberate_mark(self):
        """Mark unplayed offline is the one retreat the queue carries: a
        deliberate unwatch wins over the server's older watch (Q3/D1, ruled
        2026-09-26). It used to be refused, which contradicted the ruling
        and flipped the tick back on screen (B1)."""
        db = self.FakeDB(complete={"m1"})
        self._with_db(db)
        self._offline()
        self.assertTrue(CTL().set_watched(self.LOGIN, "m1", False))
        self.assertEqual([i for _a, i, p in db.playstate if p is False],
                         ["m1"])
        self.assertEqual([True], db.deliberate,
                         "an unwatch queued as progress would never retreat")
        self.assertEqual([("m1", False, (db.SERVER_ID, self.USER_ID))],
                         db.userdata)

    def test_nothing_downloaded_matching_is_a_refusal(self):
        db = self.FakeDB()
        self._with_db(db)
        self._offline()
        self.assertFalse(CTL().set_watched("s1", "sh9", True))

    def test_an_empty_item_id_never_reaches_the_catalog(self):
        db = self.FakeDB(complete={""})
        self._with_db(db)
        self._offline()
        self.assertFalse(CTL().set_watched("s1", "", True))
        self.assertEqual(db.playstate, [])


class TestOnlineDelegation(unittest.TestCase):
    """With a server present the change goes straight to it, and a refusal
    is reported rather than swallowed into a fake success."""

    def _client(self, fail=False):
        calls = []

        class Jellyfin:
            def item_played(self, item_id, played):
                calls.append(("played", item_id, played))
                if fail:
                    raise Boom("nope")

            def favorite(self, item_id, value):
                calls.append(("favorite", item_id, value))
                if fail:
                    raise Boom("nope")

        client = types.SimpleNamespace(jellyfin=Jellyfin())
        original = gw_deps.clientManager
        gw_deps.clientManager = types.SimpleNamespace(clients={"s1": client})
        self.addCleanup(setattr, gw_deps, "clientManager", original)
        return calls

    def test_watched_reaches_the_server(self):
        calls = self._client()
        self.assertTrue(CTL().set_watched("s1", "m1", True))
        self.assertEqual(calls, [("played", "m1", True)])

    def test_a_rejected_watched_change_reports_failure(self):
        self._client(fail=True)
        self.assertFalse(CTL().set_watched("s1", "m1", True))

    def test_favorite_reaches_the_server(self):
        calls = self._client()
        self.assertTrue(CTL().set_favorite("s1", "m1", True))
        self.assertEqual(calls, [("favorite", "m1", True)])

    def test_favorite_offline_is_a_refusal(self):
        """Favorites have no offline queue, so this must be a refusal rather
        than a silent no-op — the caller rolls its optimistic heart back."""
        original = gw_deps.clientManager
        gw_deps.clientManager = types.SimpleNamespace(clients={})
        self.addCleanup(setattr, gw_deps, "clientManager", original)
        self.assertFalse(CTL().set_favorite("s1", "m1", True))


class TestTransportActionsActuallyRun(unittest.TestCase):
    """Seek was broken for a whole commit and every check here missed it.

    Extracting PlayerGateway out of ui.py left ``import time`` behind, so
    ``_ui_seek`` raised ``NameError`` — and ``_act`` wraps actions in
    ``try/except Exception: log.error(...)``, so every HUD scrub, chapter
    jump, ±10s button and music-bar seek silently did nothing but write a log
    line. ``pm._last_ui_seek_time`` was never set either, so the
    seek-to-skip-intro exemption stopped applying.

    Nothing caught it: 1858 unit tests passed, the swallow sweep skips these
    (no ``try`` of their own), the late-bound-call tests check receiver
    *attributes* rather than module globals, and seeking renders nothing so
    the snapshots were unmoved. Only ``mypy --check-untyped-defs`` did, which
    is now wired into ``tools/mypy_gate.sh``.

    These tests are the behavioural half: they assert the action reaches the
    player, which is the thing a swallowed exception hides.
    """

    def _player(self):
        """A PlayerManager stand-in that records what it is asked to do, with
        run_action's fast path (lock free -> run inline)."""
        import jellyfin_mpv_shim.player as player_mod

        calls = []

        class FakePlayer:
            _last_ui_seek_time = 0.0

            @staticmethod
            def run_action(fn):
                fn(pm)          # the free-lock fast path

            @staticmethod
            def seek(secs, absolute=False):
                calls.append(("seek", secs, absolute))

            @staticmethod
            def play_next():
                calls.append(("next",))

        pm = FakePlayer()
        original = player_mod.playerManager
        player_mod.playerManager = pm
        self.addCleanup(setattr, player_mod, "playerManager", original)
        return pm, calls

    def test_an_absolute_seek_reaches_the_player(self):
        pm, calls = self._player()
        CTL().seek(42)
        self.assertEqual(calls, [("seek", 42.0, True)],
                         "the seek never reached the player")

    def test_a_relative_seek_reaches_the_player(self):
        pm, calls = self._player()
        CTL().seek_relative(-10)
        self.assertEqual(calls, [("seek", -10.0, False)])

    def test_a_seek_stamps_the_skip_intro_exemption(self):
        """HUD-originated seeks are exempt from seek-to-skip-intro for a
        couple of seconds, so scrubbing does not warp to the end of the
        intro. The stamp is what the player checks."""
        pm, _calls = self._player()
        CTL().seek(5)
        self.assertGreater(pm._last_ui_seek_time, 0.0,
                           "the exemption timestamp was never written")

    def test_a_plain_transport_action_still_works(self):
        # Guards the harness itself: if run_action were mis-faked, the two
        # tests above could pass for the wrong reason.
        pm, calls = self._player()
        CTL().next()
        self.assertEqual(calls, [("next",)])


class TestSwitchUserReturnsThreeDistinctThings(unittest.TestCase):
    """``switch_user`` returns a source, ``False`` for a bad PIN, or ``None``
    when the switch worked but there is nothing to browse.

    The last two being distinct is the point: reporting an unreachable
    server as a bad PIN is what made a correct PIN look wrong.
    """

    def _users(self, exists=True, locked=False, pin_ok=True):
        import jellyfin_mpv_shim.users as users_mod

        fake = types.SimpleNamespace(
            get=lambda uid: {"id": uid} if exists else None,
            is_locked=lambda uid: locked,
            verify_pin=lambda uid, pin: pin_ok,
        )
        original = users_mod.userManager
        users_mod.userManager = fake
        self.addCleanup(setattr, users_mod, "userManager", original)

    def _clients(self):
        original = gw_deps.clientManager
        gw_deps.clientManager = types.SimpleNamespace(
            switch_user=lambda uid: None, clients={}, credentials=[])
        self.addCleanup(setattr, gw_deps, "clientManager", original)

    def test_an_unknown_user_is_refused(self):
        self._users(exists=False)
        self._clients()
        self.assertIs(CTL().switch_user("u9"), False)

    def test_a_wrong_pin_is_refused(self):
        self._users(locked=True, pin_ok=False)
        self._clients()
        self.assertIs(CTL().switch_user("u1", pin="0000"), False)

    def test_a_correct_pin_proceeds_past_the_gate(self):
        self._users(locked=True, pin_ok=True)
        self._clients()
        ctl = CTL()
        ctl.rebuild_source = lambda: "SOURCE"
        self.assertEqual(ctl.switch_user("u1", pin="1234"), "SOURCE")

    def test_a_switch_with_nothing_to_browse_is_not_a_pin_failure(self):
        self._users()
        self._clients()
        ctl = CTL()
        ctl.rebuild_source = lambda: None
        ctl.offline_source = lambda: None
        result = ctl.switch_user("u1")
        self.assertIsNone(result)
        self.assertIsNot(result, False, "an empty switch must not read as a "
                                        "rejected PIN")

    def test_it_falls_back_to_the_offline_catalog(self):
        self._users()
        self._clients()
        ctl = CTL()
        ctl.rebuild_source = lambda: None
        ctl.offline_source = lambda: "OFFLINE"
        self.assertEqual(ctl.switch_user("u1"), "OFFLINE")


class TestMethodsThatDeliberatelyRaise(unittest.TestCase):
    """Not everything swallows, and the exceptions are deliberate.

    ``add_user`` / ``rename_user`` let the failure through because catching
    made the field clear and nothing happen — the caller shows the message.
    Pinning it stops a well-meaning "add a try/except everywhere" pass from
    silently restoring that bug.
    """

    def _users_that_reject(self):
        import jellyfin_mpv_shim.users as users_mod

        def reject(*_a, **_k):
            raise ValueError("that name is taken")

        original = users_mod.userManager
        users_mod.userManager = types.SimpleNamespace(
            add_user=reject, rename_user=reject)
        self.addCleanup(setattr, users_mod, "userManager", original)

    def test_add_user_propagates(self):
        self._users_that_reject()
        with self.assertRaises(ValueError):
            CTL().add_user("dup")

    def test_rename_user_propagates(self):
        self._users_that_reject()
        with self.assertRaises(ValueError):
            CTL().rename_user("u1", "dup")

    def test_the_log_and_rethrow_set_is_what_we_think_it_is(self):
        """``_sync`` catches only to log, then re-raises: the SyncPlay
        actions built on it need the caller to see the failure.

        Pinned by name because the swallow sweep excludes anything that
        re-raises. If a method silently joined this set the sweep would stop
        covering it and nothing else would notice.
        """
        _guarded, _defined, rethrowing = _controller_methods()
        self.assertEqual(
            sorted(rethrowing), ["_sync"],
            "A method started (or stopped) re-raising. If that is intended, "
            "update this list; the swallow sweep skips these.")


if __name__ == "__main__":
    unittest.main()


class TestQueueInsertion(unittest.TestCase):
    """"Add to play queue" appends; "Play next" splices in after the
    current item.

    Both reach `Media.insert_items`, whose ordering is pinned in
    test_audit_fixes. What this covers is the wiring: the two gateway
    methods differ by one boolean and nothing else would notice them
    collapsing onto the same value.

    The player module is stubbed in `sys.modules` rather than patched on the
    real one -- the gateway imports it inside the method, so a stub is
    enough, and importing the real `player` builds an mpv window this has no
    use for.
    """

    class FakeMedia:
        def __init__(self):
            self.calls = []

        def insert_items(self, ids, append=False):
            self.calls.append((list(ids), append))

    class FakeVideo:
        def __init__(self, parent):
            self.parent = parent

    class FakePlayer:
        def __init__(self, media, playing=True):
            self.video = TestQueueInsertion.FakeVideo(media) if playing else None
            self.hidden = 0

        def has_video(self):
            return self.video is not None

        def get_video(self):
            return self.video

        def upd_player_hide(self):
            self.hidden += 1

    def gateway(self, playing=True):
        media = self.FakeMedia()
        player = self.FakePlayer(media, playing)
        stub = types.ModuleType("jellyfin_mpv_shim.player")
        stub.playerManager = player
        saved = sys.modules.get("jellyfin_mpv_shim.player")
        sys.modules["jellyfin_mpv_shim.player"] = stub

        def restore():
            if saved is not None:
                sys.modules["jellyfin_mpv_shim.player"] = saved
            else:
                sys.modules.pop("jellyfin_mpv_shim.player", None)
        self.addCleanup(restore)

        gw = gw_mod.PlayerGateway.__new__(gw_mod.PlayerGateway)
        played = []
        gw.play_list = lambda ids, srv, index, **kw: played.append(
            (list(ids), srv, index))
        return gw, media, player, played

    def test_add_to_queue_appends(self):
        gw, media, player, _played = self.gateway()
        gw.queue_items("srv1", ["a", "b"])
        self.assertEqual(media.calls, [(["a", "b"], True)])
        self.assertEqual(player.hidden, 1)

    def test_play_next_inserts_after_the_current_item(self):
        gw, media, _player, _played = self.gateway()
        gw.queue_next_items("srv1", ["a"])
        self.assertEqual(media.calls, [(["a"], False)])

    def test_an_idle_player_just_plays_them(self):
        """Nothing to queue behind or in front of, and either way the user
        asked for these items. The browser hides the entry when nothing is
        playing, but a queue can empty between the menu being drawn and
        pressed."""
        for method in ("queue_items", "queue_next_items"):
            with self.subTest(method=method):
                gw, media, _player, played = self.gateway(playing=False)
                getattr(gw, method)("srv1", ["a"])
                self.assertEqual(played, [(["a"], "srv1", 0)])
                self.assertEqual(media.calls, [])

    def test_an_empty_list_does_nothing(self):
        for method in ("queue_items", "queue_next_items"):
            with self.subTest(method=method):
                gw, media, _player, played = self.gateway()
                getattr(gw, method)("srv1", [])
                self.assertEqual(media.calls, [])
                self.assertEqual(played, [])
