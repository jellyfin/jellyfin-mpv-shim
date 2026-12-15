"""#856: an episode's detail page lists the rest of its season.

jellyfin-web's renderMoreFromSeason (itemDetails/index.js): only for an
Episode with a SeasonId and SeriesId, hidden below two episodes, titled
"More from {SeasonName}", landscape cards, and placed before cast, extras
and scenes. Works offline too: the offline source answers get_episodes.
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

sys.argv = [sys.argv[0]]      # importing the shim reaches args.get_args()

from jellyfin_mpv_shim.mpvtk_browser.app import MpvtkBrowser  # noqa: E402

from tests._shell_harness import (  # noqa: E402
    FakeController, FakeSource, _SyncPool, build_scene, ids)

TALL = (1280, 3000)


def browser(item, episodes=None):
    src = FakeSource()
    src.items[item["Id"]] = item
    calls = []
    if episodes is not None:
        def get_episodes(server, series_id, season_id):
            calls.append((series_id, season_id))
            return episodes
        src.get_episodes = get_episodes
    b = MpvtkBrowser(app=None, source=src, controller=FakeController())
    b._pool = _SyncPool()
    b.server = "srv1"
    b.nav_stack = [{"kind": "detail", "item_id": item["Id"], "server": "srv1"}]
    b._load_route(b.route)
    return b, calls


def episode(iid, n):
    return {"Id": iid, "Name": "Ep %d" % n, "Type": "Episode",
            "SeriesId": "s1", "SeasonId": "se1", "SeasonName": "Season 1",
            "SeriesName": "A Show", "ParentIndexNumber": 1, "IndexNumber": n}


SEASON = [episode("e%d" % i, i) for i in range(1, 5)]


def tiles(nodes):
    return [i for i in ids(nodes) if i and i.startswith("detail-season-")
            and not i.endswith(("-pl", "-pr"))]


class MoreFromSeasonTest(unittest.TestCase):
    def test_an_episode_lists_its_season(self):
        b, calls = browser(SEASON[1], SEASON)
        nodes = build_scene(b, TALL)[0]
        self.assertEqual(calls, [("s1", "se1")])
        self.assertEqual(sorted(tiles(nodes)), ["detail-season-e%d" % i
                                                for i in range(1, 5)])
        self.assertIn("More from Season 1",
                      [n.get("text") for n in nodes if n.get("text")])

    def test_it_comes_before_the_cast(self):
        item = dict(SEASON[1], People=[{"Id": "p1", "Name": "Someone",
                                        "Type": "Actor"}])
        b, _ = browser(item, SEASON)
        # By position on screen: the scene's node order is not draw order.
        y = {n["id"]: n["y"] for n in build_scene(b, TALL)[0]
             if n.get("id") in ("detail-season", "detail-people")}
        self.assertLess(y["detail-season"], y["detail-people"])

    def test_a_season_of_one_has_no_row(self):
        b, _ = browser(SEASON[0], SEASON[:1])
        self.assertNotIn("detail-season", ids(build_scene(b, TALL)[0]))

    def test_a_film_asks_for_nothing(self):
        film = {"Id": "m1", "Name": "A Film", "Type": "Movie"}
        b, calls = browser(film, SEASON)
        self.assertEqual(calls, [])
        self.assertNotIn("detail-season", ids(build_scene(b, TALL)[0]))

    def test_a_failed_fetch_costs_the_row_and_not_the_page(self):
        def boom(*_a):
            raise RuntimeError("500")
        src_item = SEASON[1]
        b, _ = browser(src_item)
        b.source.get_episodes = boom
        b._load_route(b.route)
        nodes = build_scene(b, TALL)[0]
        self.assertIn("btn-play", ids(nodes))
        self.assertNotIn("detail-season", ids(nodes))

    def test_a_tile_opens_that_episode(self):
        b, _ = browser(SEASON[1], SEASON)
        build_scene(b, TALL)[1]["detail-season-e3"]["click"]()
        self.assertEqual((b.route["kind"], b.route["item_id"]),
                         ("detail", "e3"))


if __name__ == "__main__":
    unittest.main()
