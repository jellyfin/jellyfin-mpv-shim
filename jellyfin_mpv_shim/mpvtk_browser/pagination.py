"""``Paginator`` — paging a result set too large to hold.

Four routes (grid, person, music, music_genre) page their contents, in three
modes that share this machinery: **windowed** (``window``), a full-length
list of holes filled as they scroll into view; **infinite scroll** (``more``),
appending near the bottom; and **paginated** (``ensure``/``go``/``jump``), one
screenful at a time with a bar instead of a scrollbar.

Page state lives on the *route dict* rather than here, and ``content_h`` is a
callback rather than a method. Why each mode exists and why those two are
shaped that way: see docs/browser-shell.md section 13.
"""

import logging

from ..i18n import _
from .async_runner import claim

log = logging.getLogger("mpvtk_browser.pagination")

#: Height of the bottom pagination bar. Here rather than on the browser
#: because page sizing subtracts it; the shell draws a bar of this height.
PAGINATION_BAR_H = 48

#: Most tiles one page may hold, whatever the window size. A cap on the
#: overlay budget, not on the layout.
PAGE_MAX = 60

#: How close to the bottom of a scroller a page request is triggered.
#: Only the append-only routes still use this; see ``window`` versus
#: ``more`` below.
PAGE_SLOP = 800

#: Items one windowed fetch asks for. Equal to the repository's default page
#: limit, deliberately: the route's initial load fetches [0, limit), so page 0
#: comes out complete and the first render asks for nothing. See
#: docs/browser-shell.md section 13.
WINDOW_PAGE = 100


def spread(items, total, new, start):
    """``items`` widened to ``total`` slots, with ``new`` placed at ``start``.

    An item's index **is** its position in the library, which is what lets the
    grid be the right height and the scrollbar the right length before
    anything has been fetched; everything downstream reads a hole as "not here
    yet". A falsy ``total`` makes this a plain splice instead. See
    docs/browser-shell.md section 13.
    """
    out = list(items or ())
    new = list(new or ())
    if total:
        # A page that no longer fits is dropped rather than extending the
        # list past the total. The clamp used to run FIRST and the
        # extension below could undo it, so a page landing after the
        # library shrank left a list thousands of slots long over a total
        # of fifty -- the header reading "50 items" above a grid of holes
        # nothing would ever fill, because window() clamps its range to
        # the total and so never asks for them.
        if start >= total:
            new = []
        elif start + len(new) > total:
            del new[total - start:]
    if start + len(new) > len(out):
        out.extend([None] * (start + len(new) - len(out)))
    for i, it in enumerate(new):
        out[start + i] = it
    if total:
        if len(out) < total:
            out.extend([None] * (total - len(out)))
        elif len(out) > total:
            del out[total:]
    return out


def enabled_from_settings():
    """The global paginate-tile-grids toggle (``settings.paginated``).

    Read live so the Settings toggle takes effect on the next frame; a
    missing key (test stand-ins) reads as off.
    """
    try:
        from ..conf import settings
        return bool(getattr(settings, "paginated", False))
    except Exception:
        return False


class Paginator:
    """Infinite-scroll and fixed-page paging over a route's result set."""

    def __init__(self, run, content_h, is_current, status, invalidate,
                 enabled, cols, set_enabled=None, forget=None):
        #: An :class:`~.async_runner.AsyncRunner`.
        self.run = run
        #: ``content_h(route, size)`` -> the vertical space this route's
        #: content actually gets, chrome already subtracted.
        self._content_h = content_h
        #: ``is_current(route)`` -- whether this route is still the screen.
        #: Paging a route the user has left is the bug most of the guards
        #: below exist for.
        self._is_current = is_current
        self._status = status
        self._invalidate = invalidate
        #: ``enabled()`` -- the global paginate-tile-grids setting, read live
        #: so the Settings toggle takes effect on the next frame.
        self.enabled = enabled
        #: ``cols(width, geom)`` -- tiles across, from the tile renderer.
        self._cols = cols
        #: ``set_enabled(bool)`` -- persist the global setting.
        self._set_enabled = set_enabled or (lambda _v: None)
        #: ``forget(*scroll_ids)`` -- drop a scroll container's remembered
        #: offset. See toggle().
        self._forget = forget or (lambda *_ids: None)

    def toggle(self, route, *scroll_ids):
        """The inline Paginated checkbox: flip and persist the GLOBAL setting.

        No reload -- the data is unchanged, only how it is presented -- but
        reset the page state so turning it on lands on page 1.

        ``scroll_ids`` are the scroll containers this view has when it is
        NOT paginated; they are torn down and rebuilt across the flip and
        must not carry an offset over. ``ScrollState`` gets this right on its
        own on mpv >= 0.36 -- this is what covers the older builds with no
        ``user-data`` to answer with, where a stale remembered offset
        virtualizes the returning grid into blank spacers.
        """
        self._set_enabled(not self.enabled())
        self.reset(route)
        if scroll_ids:
            self._forget(*scroll_ids)
        self._invalidate()

    # -- infinite scroll ---------------------------------------------------

    def more(self, route, offset, maximum, get, put, fetch, error=None):
        """One page of an infinite-scroll list.

        ``get(route)`` returns ``(items, total)``, ``put(route, items, total)``
        writes them back, and ``fetch(start_index)`` asks the source for the
        next page as ``(new_items, total)``.

        Five invariants ride on the guards below: only page the route that is
        on screen, never from an empty list, never against a list being
        replaced (``_refreshing``), an in-range empty page ends the list, and
        ``_loading`` must not survive a failure. Each, and the bug behind it:
        see docs/browser-shell.md section 13.
        """
        if (not self._is_current(route) or route.get("_loading")
                or route.get("_refreshing")):
            return
        items, total = get(route)
        if not items or len(items) >= total:
            return
        if maximum - offset >= PAGE_SLOP:
            return                       # only page in near the bottom
        route["_loading"] = True
        ep = self.run.epoch
        start = len(items)

        def done(res):
            new, total2 = res
            cur, _t = get(route)
            merged = list(cur) + list(new)
            put(route, merged, total2 if new else len(merged))

        def failed(_exc):
            # The toast is about a list. Nobody asked for this page — it was
            # triggered by scrolling — so reporting it over whatever screen
            # the user moved to is noise. (An edit the user *pressed a button*
            # for is the opposite case.)
            if self._is_current(route):
                self._status(error or _("Could not load more items."))

        def clear_guard():
            route["_loading"] = False

        # clear_guard is `always`, not part of done/failed: a page dropped for
        # being stale runs neither, and a _loading left set means this route
        # never pages again — scroll to the bottom, click a tile, come back,
        # and the list is silently capped for the rest of the session.
        self.run.run(lambda: fetch(start), done, ep, on_error=failed,
                     always=clear_guard)

    # -- windowed (true virtual scroll) ------------------------------------

    def window(self, route, first, last, get, put, fetch, error=None):
        """Fetch whatever of items ``[first, last)`` is not loaded yet.

        ``get``/``put``/``fetch`` are ``more``'s, except that ``fetch`` takes
        ``(start, limit)`` -- an arbitrary offset, not just the end of the
        list -- and what comes back is spliced in at ``start`` rather than
        appended.

        Called from **render**, like ``ensure``, so the range passed must be
        the range the view actually composites. That is also why a failed
        page must not retry itself: ``_win_tried`` remembers the attempt and
        ``rewindow`` clears it on a scroll, while ``_win_load`` is a separate
        in-flight set. See docs/browser-shell.md section 13.
        """
        if not self._is_current(route):
            return
        items, total = get(route)
        if not total:
            return
        first = max(0, min(int(first), total - 1))
        last = max(first + 1, min(int(last), total))
        tried = route.setdefault("_win_tried", set())
        load = route.setdefault("_win_load", {})
        for page in range(first // WINDOW_PAGE,
                          (last - 1) // WINDOW_PAGE + 1):
            if page in tried or page in load:
                continue
            start = page * WINDOW_PAGE
            stop = min(total, start + WINDOW_PAGE)
            if all(i < len(items) and items[i] is not None
                   for i in range(start, stop)):
                continue
            tried.add(page)
            self._window_fetch(route, page, get, put, fetch, error)

    def _window_fetch(self, route, page, get, put, fetch, error):
        ep = self.run.epoch
        start = page * WINDOW_PAGE

        def done(res):
            new, total2 = res
            cur, cur_total = get(route)
            total3 = total2 or cur_total
            put(route, spread(cur, total3, new, start), total3)

        def failed(_exc):
            if self._is_current(route):
                self._status(error or _("Could not load more items."))

        # `always`, like more()'s guard and for the same reason: a window
        # dropped for being stale runs neither done nor failed, and a page
        # left in the in-flight set is one this route can never ask for
        # again. Released by token, and only while the result set is the
        # one asked about (`claim`).
        holds, release = claim(route, "_win_load", page)
        self.run.run(lambda: fetch(start, WINDOW_PAGE), done, ep,
                     on_error=failed, always=release, premise=holds)

    @staticmethod
    def rewindow(route):
        """Forget which windows have been *asked for* (not which are in
        flight).

        Called on a scroll, so a window that failed is retried when the user
        moves; and wherever the result set is replaced (a sort, a filter, a
        reload), because page 3's items are not page 3's items any more.
        """
        route.pop("_win_tried", None)

    # -- fixed pages -------------------------------------------------------

    def page_size(self, route, size, head_h, geom, pad):
        """Tiles per page = columns × rows that fit under the header. Rounds
        the row count DOWN so a page never overflows its slot (which would
        clip the last row or force a scroll); capped at PAGE_MAX for the
        overlay budget."""
        from .tile_renderer import GRID_GAP

        avail = self._content_h(route, size) - head_h - pad
        pitch = geom.strip_h + GRID_GAP
        rows = max(1, int((avail + GRID_GAP) // pitch)) if pitch > 0 else 1
        cols = self._cols(size[0], geom)
        return max(1, min(cols * rows, PAGE_MAX))

    @staticmethod
    def page_count(route, ps):
        total = route.get("_total")
        if not total or ps <= 0:
            return None
        return max(1, -(-total // ps))         # ceil

    def ensure(self, route, ps, fetch, seed=None):
        """Make the current page's items available at page size ``ps`` and
        return them (or None while a fetch is in flight).

        ``fetch(start, limit) -> (items, total)`` gets a page from the source;
        ``seed()`` is an already-loaded head of the list (the initial-load
        chunk) used to fill page 0 without a second request.

        Runs in build(), unlocked, so `replace` can land anywhere in it. Then
        this may write to containers the route no longer has, which is
        harmless, or leave a page size behind without its pages, which the
        next call takes for "no state" and starts over."""
        pages = route.get("_pages")
        if route.get("_page_size") != ps or pages is None:
            # `_page_loading` first, as in `replace`: an old-size page may
            # land at any point in this too.
            route["_page_loading"] = {}
            route["_pages"] = pages = {}
            route["_page_tried"] = set()
            route["_page_size"] = ps
        npages = self.page_count(route, ps)
        page = route.get("_page")
        cur = page or 0
        if npages is not None:
            cur = max(0, min(cur, npages - 1))
        if cur != page:
            route["_page"] = cur        # only then: `replace` writes it too
        route["_npages"] = npages
        # Asked after `pages` is settled: items read before it could be the
        # old list's, in a container registered after `replace` was through.
        head = seed() if seed and cur == 0 and 0 not in pages else None
        if head and len(head) >= ps:
            pages[0] = list(head[:ps])
        self._fetch(route, pages, cur, ps, fetch)
        for nb in (cur + 1, cur - 1):
            if nb >= 0 and (npages is None or nb < npages):
                self._fetch(route, pages, nb, ps, fetch, prefetch=True)
        keep = {cur - 1, cur, cur + 1}
        for p in [p for p in pages if p not in keep]:
            pages.pop(p, None)
        return pages.get(cur)

    def _fetch(self, route, pages, page, ps, fetch, prefetch=False):
        loading = route.get("_page_loading") or ()
        # `_page_tried` is the fixed-page twin of `_win_tried`, and it is
        # what stops a failure retrying itself forever. On a failed fetch
        # neither guard below is set -- `done` never ran, and `always=clear`
        # dropped the in-flight marker -- while AsyncRunner invalidates after
        # EVERY outcome, so the next render asks again immediately. Against a
        # fast 503 that is a continuous request/repaint loop with no user
        # input, on the pool every route load queues behind.
        #
        # Only failures go in it, so an evicted-but-successful page is still
        # re-fetched normally. Cleared by `go` (the user moving pages, as
        # `rewindow` clears `_win_tried` on a scroll), by `reset`, and by a
        # page-size change.
        if page in pages or page in loading or page in route.get(
                "_page_tried", ()):
            return
        ep = self.run.epoch
        start = page * ps
        # The premise: this page size and this result set. A page number
        # means nothing on its own -- "page 2" is items 24..35 at ps=12 and
        # 60..89 at ps=30 -- and the epoch cannot see a resize (or the
        # now-playing bar appearing, the same thing to page_size): nothing
        # navigated. Both replace or drop `_page_loading`, so the container
        # this request registered in is the premise (`claim`).
        holds, release = claim(route, "_page_loading", page)

        def done(res):
            items, total = res
            # Into the cache it was asked for, whatever the route holds now.
            pages[page] = list(items)
            if total:
                route["_total"] = total

        def failed(_exc):
            # Remember it, or the next repaint asks again. setdefault-shaped
            # like `clear` below, because `reset` may have replaced the route's
            # keys while this was in flight.
            route.setdefault("_page_tried", set()).add(page)
            # A prefetch nobody asked for stays silent; a page the user is
            # waiting on says so (mirrors more()'s toast rule).
            if not prefetch and self._is_current(route):
                self._status(_("Could not load this page."))

        self.run.run(lambda: fetch(start, ps), done, ep,
                     on_error=failed, always=release, premise=holds)

    def replace(self, route, *keys):
        """Drop a route's result set: ``keys``, where that route keeps its
        items, and the paging state with them. The one way to do it
        (docs/browser-shell.md section 13).

        The marks of what is in flight go first, because they are what a
        request's answer checks (`claim`): popped after the items, they let
        the old answer write into the new list, where a filled slot is never
        asked for again. Under the runner's lock for the same reason, so an
        answer already being applied finishes before any of this."""
        with self.run.writing():
            for k in ("_page_loading", "_win_load"):
                route.pop(k, None)
            for k in keys:
                route.pop(k, None)
            self.reset(route)

    @staticmethod
    def reset(route):
        """Drop the page cache and return to page 1, for a change in how the
        same items are paged. A new result set is `replace`."""
        for k in ("_page_loading", "_win_load", "_pages", "_page_size",
                  "_page_tried", "_npages", "_win_tried"):
            route.pop(k, None)
        route["_page"] = 0

    def go(self, route, page):
        """Jump to a page (0-based); ``ensure`` clamps into range next frame,
        so an out-of-range target from Last/typing is harmless.

        Forgets failed attempts, exactly as ``rewindow`` does on a scroll: a
        deliberate move is the user asking again, and without this a page that
        failed once is dead for the rest of the session.
        """
        route["_page"] = page
        route.pop("_page_tried", None)
        self._invalidate()

    def jump(self, route, text):
        """The page-number box: a 1-based page to go to."""
        try:
            n = int(str(text).strip())
        except (TypeError, ValueError):
            return
        self.go(route, max(0, n - 1))
