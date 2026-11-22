"""A page request answering after its premise changed does nothing.

Two requests for "page 0" can be in flight at once: one asked at the old page
size or under the old filter, one asked since. The old one landing must not
release the new one's in-flight mark (a repaint then asks again, and the
requests walk) or mark the new result set's page as failed. Plan
2026-11-21-mpv-ownership-refactor, L14; each case was red at the base.

Driven through the real `AsyncRunner` on a pool that holds jobs until
released, which is the only way two requests are in flight at once.
"""

# Run as a script, this is what puts the repo root on sys.path -- without
# it `jellyfin_mpv_shim` resolves to whatever is pip-installed. A no-op
# under `discover`; tests/test_module_paths.py is the guard.
if __name__ == "__main__":
    import os
    import sys

    sys.path.insert(0, os.path.dirname(
        os.path.dirname(os.path.abspath(__file__))))

import sys
import unittest

sys.argv = [sys.argv[0]]

from jellyfin_mpv_shim.mpvtk_browser.async_runner import AsyncRunner  # noqa: E402
from jellyfin_mpv_shim.mpvtk_browser.pagination import Paginator  # noqa: E402

from _shell_harness import _DeferredPool  # noqa: E402


class _Case(unittest.TestCase):
    def setUp(self):
        self.pool = _DeferredPool()
        self.run = AsyncRunner()
        self.addCleanup(self.run.shutdown)
        self.run.pool = self.pool
        self.statuses = []
        self.pg = Paginator(self.run, content_h=lambda r, s: 600,
                            is_current=lambda r: True,
                            status=lambda *a, **k: self.statuses.append(a),
                            invalidate=lambda: None, enabled=lambda: True,
                            cols=lambda *a, **k: 4)
        self.route = {"_total": 1000, "_page": 0}
        self.failing = False

    def fetch(self, start, limit):
        if self.failing:
            raise RuntimeError("503")
        return [0] * limit, 1000


class _Interrupted(dict):
    """A route where something else happens at its nth read or write."""
    at = None

    def _step(self):
        if self.at is not None:
            self.at -= 1
            if self.at < 0:
                self.at = None
                self.then()

    def get(self, *a):
        self._step()
        return dict.get(self, *a)

    def __getitem__(self, k):
        self._step()
        return dict.__getitem__(self, k)

    def __setitem__(self, k, v):
        self._step()
        dict.__setitem__(self, k, v)

    def setdefault(self, *a):
        self._step()
        return dict.setdefault(self, *a)


class AReplaceInsideABuildTest(_Case):
    """`ensure` runs unlocked in build(), and a new result set can arrive at
    any point in it. One frame may come out wrong; none after it."""

    def build(self, route, ps):
        # The query is read when the request is made (`grid._fetch_at`).
        return self.pg.ensure(
            route, ps,
            lambda start, limit: (["%s%d" % (route.which, i) for i in range(
                start, start + limit)], 1000),
            seed=lambda: route.get("_items"))

    def swap(self, route):
        self.pg.replace(route, "_items")
        route.which = "new"
        dict.__setitem__(route, "_items", ["new%d" % i for i in range(100)])

    def test_at_every_step_of_it(self):
        steps = 0
        for first, ps in ((12, 12), (12, 30), (None, 12)):
            for page in (0, 2):
                for at in range(200):
                    route = _Interrupted(
                        _total=1000, _page=page,
                        _items=["old%d" % i for i in range(100)])
                    route.which = "old"
                    route.then = lambda: self.swap(route)
                    if first:
                        self.build(route, first)
                        self.pool.drain()
                    route.at = at
                    self.build(route, ps)
                    if route.at is not None:
                        break               # past the last step
                    steps += 1
                    with self.subTest(first=first, ps=ps, page=page, at=at):
                        for _ in range(3):
                            self.pool.drain()
                            shown = self.build(route, ps)
                        self.assertEqual(0, route["_page"])
                        self.assertEqual(
                            ["new%d" % i for i in range(ps)], shown)
                        self.assertEqual([], [
                            i for p in route["_pages"].values() for i in p
                            if i.startswith("old")])
                else:
                    self.fail("never got past the last step")
        self.assertGreater(steps, 60, "the premise")


class AResizeTest(_Case):
    def test_an_old_size_landing_keeps_the_new_requests_in_flight(self):
        sizes = (12, 30, 12, 30)
        for step, ps in enumerate(sizes):
            old = len(self.pool.queued)
            self.pg.ensure(self.route, ps, self.fetch)
            asked = len(self.pool.queued) - old
            # The previous size's requests answer after the resize.
            for _ in range(old):
                self.pool.release(0)
            before = len(self.pool.queued)
            self.pg.ensure(self.route, ps, self.fetch)      # a repaint
            self.assertEqual(before, len(self.pool.queued),
                             "step %d: a repaint asked again for a page "
                             "still in flight" % step)
            self.assertEqual(asked, len(self.pool.queued))
        self.pool.drain()
        self.assertEqual([0] * 30, self.pg.ensure(self.route, 30, self.fetch))


class AFilterChangeTest(_Case):
    def test_an_old_filters_failure_is_not_the_new_ones(self):
        for step in range(3):
            self.pg.ensure(self.route, 12, self.fetch)
            old = len(self.pool.queued)
            Paginator.reset(self.route)          # what a filter change does
            self.run.bump()
            self.pg.ensure(self.route, 12, self.fetch)
            self.failing = True
            for _ in range(old):                 # the old filter's answers
                self.pool.release(0)
            self.failing = False
            self.assertNotIn(0, self.route.get("_page_tried", set()),
                             "step %d: the old filter's failure marked the "
                             "new filter's page as failed" % step)
            self.assertEqual([], self.statuses,
                             "step %d: told the user a page failed that "
                             "nobody is looking at any more" % step)
            self.pool.drain()
            self.assertEqual([0] * 12,
                             self.pg.ensure(self.route, 12, self.fetch))


class AWindowedLoadTest(_Case):
    def setUp(self):
        super().setUp()
        self.items = [None] * 1000

    def get(self, route):
        return self.items, 1000

    def put(self, route, items, total):
        self.items = items

    def test_an_old_window_landing_keeps_the_new_one_in_flight(self):
        for step in range(3):
            self.items = [None] * 1000
            self.pg.window(self.route, 0, 40, self.get, self.put, self.fetch)
            old = len(self.pool.queued)
            Paginator.reset(self.route)
            self.run.bump()
            self.pg.window(self.route, 0, 40, self.get, self.put, self.fetch)
            asked = len(self.pool.queued) - old
            for _ in range(old):
                self.pool.release(0)
            Paginator.rewindow(self.route)       # the user scrolls
            self.pg.window(self.route, 0, 40, self.get, self.put, self.fetch)
            self.assertEqual(asked, len(self.pool.queued),
                             "step %d: a window still in flight was asked "
                             "for again" % step)
            self.pool.drain()


class _Route(dict):
    """A route that calls ``step`` after every write to it, which is where
    another thread could have come in."""

    step = None

    def _wrote(self):
        if self.step is not None:
            self.step()

    def pop(self, *args):
        value = super().pop(*args)
        self._wrote()
        return value

    def __setitem__(self, key, value):
        super().__setitem__(key, value)
        self._wrote()


class AnOldAnswerDuringTheSwapTest(unittest.TestCase):
    """Each place that replaces a result set, with a request from the old one
    answering between every two of its writes. Nothing of the old list may be
    in the new: a filled slot is never asked for again."""

    TOTAL = 400

    def browser(self, kind):
        from _shell_harness import FakeSource
        from jellyfin_mpv_shim.mpvtk_browser.app import MpvtkBrowser

        source = FakeSource()
        self.age = "old"

        def get_library_items(_srv, _parent, **kw):
            start = kw.get("start_index", 0)
            limit = kw.get("limit") or 100
            return ([{"Id": "%s%d" % (self.asked, i), "Name": "x"}
                     for i in range(start, min(self.TOTAL, start + limit))],
                    self.TOTAL)

        source.get_library_items = get_library_items
        b = MpvtkBrowser(app=None, source=source)
        self.addCleanup(b.shutdown)
        b._async._pool.shutdown(wait=True, cancel_futures=True)
        self.pool = b._pool = _DeferredPool()
        b.invalidate = lambda *a, **k: None
        b.server = "srv1"
        route = _Route(kind=kind, server="srv1", parent_id="lib1",
                       item_id="lib1", _total=self.TOTAL,
                       _items=[{"Id": "old%d" % i} for i in range(100)]
                       + [None] * (self.TOTAL - 100))
        b.nav_stack = [route]
        return b, route

    def land_old(self):
        """The old request's answer, as one worker would apply it."""
        self.asked = "old"
        self.pool.release(0)

    def old_in(self, route):
        found = [i["Id"] for i in (route.get("_items") or []) if i]
        for page in (route.get("_pages") or {}).values():
            found += [i["Id"] for i in page if i]
        return [i for i in found if i.startswith("old")]

    def each_step(self, swap, ask):
        """Run ``swap`` once per write it makes, the old answer landing after
        that write."""
        at, steps = 0, 1
        while at < steps:
            b, route = self.browser("grid")
            ask(b, route)
            self.assertEqual(1, len(self.pool.queued), "nothing in flight")
            seen = [0]

            def step():
                if seen[0] == at:
                    seen[0] += 1            # before: landing writes too
                    self.land_old()
                    return
                seen[0] += 1

            route.step = step
            swap(b, route)
            route.step = None
            steps = seen[0]
            with self.subTest(after_write=at, of=steps):
                self.assertEqual([], self.old_in(route)[:3])
            at += 1
        self.assertGreater(steps, 2)

    @staticmethod
    def ask_window(b, route):
        b._page_for(route)._window(100, 160)

    def grid_site(self, name, *args):
        def swap(b, route):
            # The reload that follows is a new request of the new query; it
            # is not answered here.
            getattr(b._page_for(route), name)(*args)
        return swap

    def test_a_filter_or_a_sort(self):
        self.each_step(self.grid_site("_reload"), self.ask_window)

    def test_the_collections_toggle(self):
        self.each_step(self.grid_site("_toggle_collections"),
                       self.ask_window)

    def test_new_artwork_tags(self):
        def swap(b, route):
            page = b._page_for(route)
            route["_view"] = {"imageType": ["Banner"]}
            page._redraw_or_refetch({})

        self.each_step(swap, self.ask_window)

    def test_the_apps_own_three(self):
        for name, args in (("_refetch_underneath", True),
                           ("_retry_route", True),
                           ("after_playlist_deleted", False)):
            with self.subTest(name):
                self.each_step(
                    lambda b, route: getattr(b, name)(
                        *((route,) if args else ("gone",))),
                    self.ask_window)

    def test_a_resize(self):
        def fetch(start, limit):
            return [{"Id": "%s%d" % (self.asked, i)}
                    for i in range(start, start + limit)], self.TOTAL

        def ask(b, route):
            route["_items"] = None
            route["_total"] = 12            # one page: nothing to prefetch
            b._pages.ensure(route, 12, fetch)
            route["_total"] = self.TOTAL

        def swap(b, route):
            b._pages.ensure(route, 30, fetch)

        self.each_step(swap, ask)

    def test_an_answer_already_being_applied_is_not_split(self):
        """It read the old list, and is about to write it back."""
        import threading

        b, route = self.browser("grid")
        swapped = threading.Thread(
            target=b._pages.replace, args=(route, "_items"), daemon=True)

        def get(r):
            items = r.get("_items") or []
            swapped.start()
            swapped.join(0.2)
            return items, self.TOTAL

        def put(r, items, total):
            r["_items"] = items

        b._pages._window_fetch(route, 1, get, put,
                               lambda start, limit: ([], self.TOTAL), None)
        self.land_old()
        swapped.join(5)
        self.assertEqual([], self.old_in(route)[:3])


if __name__ == "__main__":
    unittest.main()
