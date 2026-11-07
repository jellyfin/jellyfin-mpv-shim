"""#789: a TV library's Upcoming screen.

After jellyfin-web's tvupcoming: `GET /Shows/Upcoming` scoped to the
library, a row per air day in the order the server sends, landscape cards
captioned with their series. The door is offered on a TV library only when
the source can answer -- the offline catalog cannot (it has no unaired
episodes), so the button is simply not there offline.
"""

# Run as a script, this is what puts the repo root on sys.path -- without
# it `jellyfin_mpv_shim` resolves to whatever is pip-installed. A no-op
# under `discover`; tests/test_module_paths.py is the guard.
if __name__ == "__main__":
    import os
    import sys

    sys.path.insert(0, os.path.dirname(
        os.path.dirname(os.path.abspath(__file__))))

import datetime
import os
import sys
import time
import unittest
from unittest import mock

sys.argv = [sys.argv[0]]      # importing the shim reaches args.get_args()

from jellyfin_mpv_shim.mpvtk_browser import live_tv  # noqa: E402
from jellyfin_mpv_shim.mpvtk_browser.app import MpvtkBrowser  # noqa: E402

from tests._shell_harness import (  # noqa: E402
    FakeController, FakeSource, _SyncPool, build_scene, ids)

TALL = (1280, 3000)


def ep(iid, premiere):
    return {"Id": iid, "Name": "Ep " + iid, "Type": "Episode",
            "SeriesName": "A Show", "SeriesId": "s1",
            "PremiereDate": premiere}


UPCOMING = [ep("u1", "2026-11-10T12:00:00.0000000Z"),
            ep("u2", "2026-11-10T13:00:00.0000000Z"),
            ep("u3", "2026-11-12T12:00:00.0000000Z")]


def browser(route, upcoming=None, can=True):
    src = FakeSource()
    calls = []
    if can:
        def get_upcoming(server, parent_id):
            calls.append(parent_id)
            return list(upcoming or [])
        src.get_upcoming = get_upcoming
    b = MpvtkBrowser(app=None, source=src, controller=FakeController())
    b._pool = _SyncPool()
    b.server = "srv1"
    b.nav_stack = [dict(route, server="srv1")]
    b._load_route(b.route)
    return b, calls


UPCOMING_ROUTE = {"kind": "upcoming", "parent_id": "lib-tv",
                  "title": "Upcoming"}


class UpcomingPageTest(unittest.TestCase):
    def test_a_row_per_air_day_in_the_servers_order(self):
        b, calls = browser(UPCOMING_ROUTE, UPCOMING)
        nodes = build_scene(b, TALL)[0]
        self.assertEqual(calls, ["lib-tv"])
        # Document order: ids() is a set.
        rows = list(dict.fromkeys(
            n["id"] for n in nodes if n.get("id") in (
                "upcoming-0", "upcoming-1", "upcoming-2")))
        self.assertEqual(rows, ["upcoming-0", "upcoming-1"])
        days = [live_tv.fmt_day(live_tv.parse_time(item["PremiereDate"]))
                for item in (UPCOMING[0], UPCOMING[2])]
        texts = [n.get("text") for n in nodes if n.get("text") in days]
        self.assertEqual(list(dict.fromkeys(texts)), days)
        tiles = [n["id"] for n in nodes
                 if n.get("id") in ("upcoming-0-u1", "upcoming-0-u2",
                                    "upcoming-1-u3")]
        self.assertEqual(list(dict.fromkeys(tiles)),
                         ["upcoming-0-u1", "upcoming-0-u2", "upcoming-1-u3"])

    def test_a_tile_is_the_episodes_thumb_captioned_with_its_series(self):
        # jellyfin-web tvupcoming.js: the episode's own still, the series as
        # the title -- not the series poster in a wide slot.
        from jellyfin_mpv_shim.mpvtk_browser import components
        from jellyfin_mpv_shim.mpvtk_browser.tile_renderer import TileRenderer
        asked, titles = [], []
        real_poster, real_lines = TileRenderer.poster_for, components.tile_lines

        def poster(self, item, geom, image_type="Primary", inherit=True):
            asked.append((item.get("Id"), image_type))
            return real_poster(self, item, geom, image_type, inherit)

        def lines(item, *a, **kw):
            out = real_lines(item, *a, **kw)
            titles.append((item.get("Id"), out[0]))
            return out

        b, _ = browser(UPCOMING_ROUTE, UPCOMING)
        with mock.patch.object(TileRenderer, "poster_for", poster), \
                mock.patch.object(components, "tile_lines", lines):
            build_scene(b, TALL)
        ours = ("u1", "u2", "u3")
        self.assertEqual({t for i, t in asked if i in ours}, {"Thumb"})
        # The caption is baked into the strip, so read it where it is made.
        self.assertEqual({t for i, t in titles if i in ours}, {"A Show"})

    @unittest.skipUnless(hasattr(time, "tzset"), "needs time.tzset")
    def test_a_midnight_utc_air_date_groups_on_the_local_day(self):
        # jellyfin-web parity, on purpose (docs/do-not-fix.md): an NFO date
        # is midnight UTC, so west of UTC it lands a day early.
        old = os.environ.get("TZ")
        self.addCleanup(time.tzset)
        self.addCleanup(lambda: os.environ.pop("TZ", None) if old is None
                        else os.environ.__setitem__("TZ", old))
        os.environ["TZ"] = "America/New_York"
        time.tzset()
        b, _ = browser(UPCOMING_ROUTE,
                       [ep("n1", "2026-11-10T00:00:00.0000000Z")])
        texts = [n.get("text") for n in build_scene(b, TALL)[0]]
        self.assertIn(live_tv.fmt_day(datetime.date(2026, 11, 9)), texts)
        self.assertNotIn(live_tv.fmt_day(datetime.date(2026, 11, 10)), texts)

    def test_nothing_upcoming_says_so(self):
        b, _ = browser(UPCOMING_ROUTE, [])
        nodes = build_scene(b, TALL)[0]
        self.assertNotIn("upcoming-0", ids(nodes))
        self.assertTrue(any("upcoming" in (n.get("text") or "").lower()
                            for n in nodes))

    def test_a_tile_opens_the_episode(self):
        b, _ = browser(UPCOMING_ROUTE, UPCOMING)
        build_scene(b, TALL)[1]["upcoming-0-u2"]["click"]()
        self.assertEqual((b.route["kind"], b.route["item_id"]),
                         ("detail", "u2"))


class UpcomingDoorTest(unittest.TestCase):
    GRID = {"kind": "grid", "parent_id": "lib-tv", "collection_type":
            "tvshows", "title": "Shows"}

    def test_a_tv_library_offers_it_and_it_opens_scoped(self):
        b, _ = browser(self.GRID, UPCOMING)
        handlers = build_scene(b, TALL)[1]
        handlers["grid-upcoming"]["click"]()
        self.assertEqual((b.route["kind"], b.route["parent_id"]),
                         ("upcoming", "lib-tv"))

    def test_a_source_that_cannot_answer_offers_nothing(self):
        b, _ = browser(self.GRID, can=False)
        self.assertNotIn("grid-upcoming", ids(build_scene(b, TALL)[0]))

    def test_a_film_library_offers_nothing(self):
        b, _ = browser(dict(self.GRID, collection_type="movies"), UPCOMING)
        self.assertNotIn("grid-upcoming", ids(build_scene(b, TALL)[0]))


class GroupByDayKeyTest(unittest.TestCase):
    def test_the_key_names_the_date_field(self):
        groups = live_tv.group_by_day(UPCOMING, key="PremiereDate")
        self.assertEqual([len(g[1]) for g in groups], [2, 1])

    def test_the_default_is_still_the_programmes_start(self):
        progs = [{"StartDate": UPCOMING[0]["PremiereDate"]}]
        self.assertEqual(len(live_tv.group_by_day(progs)), 1)
        self.assertNotEqual(live_tv.group_by_day(progs)[0][0], "Scheduled")


if __name__ == "__main__":
    unittest.main()
