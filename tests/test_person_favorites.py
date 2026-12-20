"""Favorite people from their credits, and find them again in Favorites."""

if __name__ == "__main__":
    import os
    import sys

    sys.path.insert(0, os.path.dirname(
        os.path.dirname(os.path.abspath(__file__))))

import copy
import unittest

from jellyfin_mpv_shim.mpvtk_browser.app import MpvtkBrowser
from jellyfin_mpv_shim.mpvtk_browser.repository import LibrarySource
from tests._shell_harness import (
    FakeController, FakeSource, _DeferredPool, _SyncPool, build_scene,
    ids, menu_pick,
)


PERSON = {"Id": "p1", "Name": "Actor One", "Type": "Person",
          "UserData": {"IsFavorite": True}}


class PersonFavoritesTest(unittest.TestCase):
    def setUp(self):
        self.src = FakeSource()
        self.src.items["p1"] = copy.deepcopy(PERSON)
        self.ctl = FakeController()
        self.b = MpvtkBrowser(app=None, source=self.src, controller=self.ctl)
        self.b._pool = _SyncPool()
        self.b.server = "other-login"
        self.b.route["server"] = "srv1"

    def test_cast_menu_reads_the_existing_favorite_before_toggling(self):
        # People embedded in a movie's DTO carry no UserData.
        cast = {"Id": "p1", "Name": "Actor One", "Type": "Person"}
        self.b._open_tile_menu(cast, 10, 10)
        self.assertIsNotNone(self.b._menu)
        entries = self.b._tile_menu_entries(cast)
        self.assertEqual([e[2] for e in entries], ["favorite"])
        self.assertEqual(entries[0][0], "Remove from favorites")
        menu_pick(self.b, "favorite")
        self.assertIn(("set_favorite", ("srv1", "p1", False)),
                      self.ctl.transport)

    def test_a_late_person_fetch_cannot_replace_another_menu(self):
        self.b._pool = _DeferredPool()
        self.b._open_tile_menu(dict(PERSON), 10, 10)
        self.b._open_tile_menu({"Id": "m1", "Type": "Movie"}, 20, 20)
        self.b._pool.drain()
        self.assertEqual(self.b._menu["item"]["Id"], "m1")

    def test_dismissing_a_pending_menu_keeps_it_closed(self):
        self.b._pool = _DeferredPool()
        self.b._open_tile_menu(dict(PERSON), 10, 10)
        # A click outside must reach a real menu while the read is pending.
        nodes, handlers = build_scene(self.b)
        self.assertNotIn("tilemenu", ids(nodes))
        handlers["tilemenu-loading"]["dismiss"]()
        self.b._pool.drain()
        self.assertIsNone(self.b._menu)

    def test_leaving_before_the_menu_loads_releases_it_even_on_failure(self):
        self.b._pool = _DeferredPool()
        for fails in (False, True):
            def fetch(*_a):
                if fails:
                    raise OSError("offline")
                return dict(PERSON)

            self.src.get_item = fetch
            self.b._open_tile_menu(dict(PERSON), 10, 10)
            self.b.navigate({"kind": "favorites", "server": "srv1"})
            self.b._pool.drain()
            self.assertIsNone(self.b._menu)
            self.assertFalse(self.b.status)

    def test_a_person_never_offers_file_actions_or_an_offline_write(self):
        item = dict(PERSON, CanDelete=True)
        self.assertEqual([entry[2] for entry in self.b._tile_menu_entries(item)],
                         ["favorite"])
        self.b.set_offline(True)
        self.assertEqual(self.b._tile_menu_entries(item), [])

    def test_failed_person_fetch_does_not_offer_a_guessed_favorite(self):
        def fail(*_a, **_kw):
            raise OSError("offline")

        self.src.get_item = fail
        self.b._open_tile_menu(dict(PERSON), 10, 10)
        self.assertIsNone(self.b._menu)
        self.assertIn("Failed to load", self.b.status)
        self.assertNotIn("set_favorite", [c[0] for c in self.ctl.transport])

    def test_missing_user_data_leaves_credits_but_no_guessed_action(self):
        self.src.items["p1"] = dict(PERSON, UserData=None)
        self.b._open_tile_menu(dict(PERSON), 10, 10)
        self.assertIsNone(self.b._menu)
        self.b._open_item(dict(PERSON))
        nodes, _handlers = build_scene(self.b)
        self.assertIn("person-sort", ids(nodes))
        self.assertTrue(self.b.route["_items"])
        self.assertNotIn("person-favorite", ids(nodes))

    def test_a_slow_person_read_survives_a_detour_into_a_film(self):
        self.b._pool = _DeferredPool()
        self.b._open_item(dict(PERSON))
        self.b._pool.release()
        self.assertTrue(self.b.route["_items"])
        self.b._open_item(self.b.route["_items"][0])
        self.b._pool.drain()
        self.b.go_back()
        self.b._pool.drain()
        self.assertIn("person-favorite", ids(build_scene(self.b)[0]))

    def test_person_page_can_unfavorite_and_favorite_without_a_redraw(self):
        self.b._open_item(dict(PERSON))
        _nodes, handlers = build_scene(self.b)
        click = handlers["person-favorite"]["click"]
        invalidations = []
        self.b.invalidate = lambda: invalidations.append(True)
        for expected in (False, True, False):
            click()
            self.assertEqual(self.ctl.transport[-1],
                             ("set_favorite", ("srv1", "p1", expected)))
        self.assertTrue(invalidations, "favorite changed without a repaint")

    def test_a_refused_favorite_restores_the_person_page(self):
        self.ctl.set_favorite = lambda *_a: False
        self.b._open_item(dict(PERSON))
        _nodes, handlers = build_scene(self.b)
        self.b._pool = _DeferredPool()
        handlers["person-favorite"]["click"]()
        self.assertFalse(self.b.route["_person"]["UserData"]["IsFavorite"])
        self.b._pool.drain()
        self.assertTrue(self.b.route["_person"]["UserData"]["IsFavorite"])

    def _open_favorites(self):
        self.src.favorite_rows = [{"key": "people", "title": "People",
                                   "types": "Person",
                                   "items": [copy.deepcopy(PERSON)]}]
        self.src.list_items = [copy.deepcopy(PERSON)]
        self.b.navigate({"kind": "favorites", "server": "srv1"})

    def test_people_row_opens_a_paged_portrait_list(self):
        self._open_favorites()
        nodes, handlers = build_scene(self.b)
        self.assertIn("fav-people-p1", ids(nodes))
        handlers["fav-people-more"]["click"]()
        self.assertEqual(self.b.route["list"],
                         {"type": "items", "include_item_types": "Person",
                          "is_favorite": True, "shape": "poster"})
        self.assertNotIn("list-sort", ids(build_scene(self.b)[0]))

    def test_back_after_unfavoriting_refreshes_both_lists(self):
        self._open_favorites()
        self.b._pages.enabled = lambda: True
        build_scene(self.b)[1]["fav-people-more"]["click"]()
        self.assertIn("grid-0-p1", ids(build_scene(self.b)[0]))
        self.b._open_item(self.b.route["_items"][0])
        self.src.favorite_rows = []
        self.src.list_items = []
        build_scene(self.b)[1]["person-favorite"]["click"]()
        self.b.go_back()
        self.assertNotIn("grid-0-p1", ids(build_scene(self.b)[0]))
        self.b.go_back()
        self.assertNotIn("fav-people-p1", ids(build_scene(self.b)[0]))

    def test_menu_removal_refreshes_only_after_the_write_lands(self):
        self._open_favorites()
        self.b._open_tile_menu(self.b.route["_data"][0]["items"][0], 10, 10)
        self.b._pool = _DeferredPool()
        menu_pick(self.b, "favorite")
        self.assertIn("fav-people-p1", ids(build_scene(self.b)[0]))
        self.src.favorite_rows = []
        self.b._pool.drain()
        self.assertNotIn("fav-people-p1", ids(build_scene(self.b)[0]))

    def test_a_pool_worker_never_loads_a_page_itself(self):
        """The write lands on a pool worker (`ItemActions._fire`); page loads
        are the loop thread's (docs/browser-shell.md, the thread contract).
        The worker marks the page, and the next build reloads it."""
        self._open_favorites()
        build_scene(self.b)
        loads = []
        real = self.b._load_route
        self.b._load_route = lambda route, epoch=None: (
            loads.append(route["kind"]), real(route, epoch))
        self.src.favorite_rows = []
        self.b._favorite_changed(dict(PERSON), "srv1", False)
        self.assertEqual([], loads, "the worker started a page load")
        self.assertNotIn("fav-people-p1", ids(build_scene(self.b)[0]))
        self.assertEqual(["favorites"], loads)
        build_scene(self.b)
        self.assertEqual(["favorites"], loads, "it reloaded on every frame")

    def test_removing_a_person_on_page_two_keeps_the_reading_position(self):
        self._open_favorites()
        self.src.list_items = [
            dict(PERSON, Id="p%d" % i) for i in range(20)]
        self.b._pages.enabled = lambda: True
        build_scene(self.b)[1]["fav-people-more"]["click"]()
        build_scene(self.b)
        route = self.b.route
        self.b._page_go(route, 1)
        build_scene(self.b)
        person = route["_pages"][1][0]
        self.src.items[person["Id"]] = copy.deepcopy(person)
        self.b._open_item(person)
        self.src.list_items.remove(person)
        build_scene(self.b)[1]["person-favorite"]["click"]()
        self.b.go_back()
        build_scene(self.b)
        self.assertEqual(route["_page"], 1)
        self.assertEqual(route["_total"], 19)
        self.assertNotIn(person, route["_pages"][1])

    def test_a_cast_edit_updates_forward_history_on_its_server_only(self):
        self.b._open_item(dict(PERSON))
        page = self.b.route
        self.b.go_back()
        self.b._actions.toggle_favorite(copy.deepcopy(PERSON), "other-login")
        self.assertTrue(page["_person"]["UserData"]["IsFavorite"])
        self.b._open_tile_menu(dict(PERSON), 10, 10)
        menu_pick(self.b, "favorite")
        self.b.go_forward()
        self.assertIs(self.b.route, page)
        self.assertFalse(page["_person"]["UserData"]["IsFavorite"])


class _PeopleApi:
    """10.11's /Persons ignores StartIndex and counts AFTER Limit."""

    def __init__(self):
        self.calls = []

    def items(self, **_kw):
        return {"Items": [], "TotalRecordCount": 0}

    def _get(self, handler, params):
        self.calls.append((handler, dict(params)))
        people = [dict(PERSON, Id="p%d" % i,
                       UserData={"IsFavorite": i % 2 == 0})
                  for i in range(242)]
        if params.get("IsFavorite"):
            people = [p for p in people if p["UserData"]["IsFavorite"]]
        if params.get("Limit"):
            people = people[:params["Limit"]]
        return {"Items": people, "TotalRecordCount": len(people)}


class PeopleFavoriteQueryTest(unittest.TestCase):
    def setUp(self):
        self.api = _PeopleApi()
        self.src = LibrarySource.__new__(LibrarySource)
        self.src._conns = {"srv": type("C", (), {"api": self.api})()}

    def test_favorites_query_the_people_endpoint_with_user_data(self):
        rows = self.src.get_favorite_sections("srv")
        people = next(row for row in rows if row["key"] == "people")
        self.assertEqual(len(people["items"]), 24)
        self.assertTrue(all(p["UserData"]["IsFavorite"]
                            for p in people["items"]))
        handler, params = self.api.calls[0]
        self.assertEqual(handler, "Persons")
        self.assertEqual(params["UserId"], "{UserId}")
        self.assertTrue(params["IsFavorite"])
        self.assertTrue(params["EnableUserData"])
        self.assertEqual(params["Limit"], 24)
        self.assertNotIn("StartIndex", params)

    def test_drilldown_can_reach_every_favorite_beyond_the_first_row(self):
        spec = {"type": "items", "include_item_types": "Person",
                "is_favorite": True}
        found = []
        for start in range(0, 121, 24):
            items, total = self.src.get_list("srv", spec,
                                              start_index=start, limit=24)
            found.extend(p["Id"] for p in items)
            self.assertEqual(total, 121)
        self.assertEqual(found, ["p%d" % i for i in range(0, 242, 2)])

    def test_paging_reuses_one_complete_favorite_set(self):
        src = FakeSource()
        src.get_list = self.src.get_list
        src.get_favorite_sections = self.src.get_favorite_sections
        b = MpvtkBrowser(app=None, source=src, controller=FakeController())
        b._pool = _SyncPool()
        b.server = "srv"
        b._pages.enabled = lambda: True
        b.navigate({"kind": "favorites", "server": "srv"})
        self.api.calls.clear()
        build_scene(b)[1]["fav-people-more"]["click"]()
        build_scene(b)
        found = []
        for page in range(b.route["_npages"]):
            b._page_go(b.route, page)
            build_scene(b)
            found.extend(p["Id"] for p in b.route["_pages"][page])
        self.assertEqual(found, ["p%d" % i for i in range(0, 242, 2)])
        self.assertEqual(len(self.api.calls), 1)
        self.assertNotIn("Limit", self.api.calls[0][1])
        self.assertNotIn("StartIndex", self.api.calls[0][1])


if __name__ == "__main__":
    unittest.main()
