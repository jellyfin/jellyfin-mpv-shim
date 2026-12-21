"""Two saved logins for one account become one (#873, users.merge_twin_credentials).

The rules are docs/auth-headers.md section 5. What each login here looks like
is what a real sign-in and a real refused token leave behind: the apiclient
under test is the real one, against `_fake_jellyfin.FakeJellyfin`.
"""

if __name__ == "__main__":
    import os
    import sys

    sys.path.insert(0, os.path.dirname(
        os.path.dirname(os.path.abspath(__file__))))

import itertools
import json
import os
import unittest
from unittest import mock

from jellyfin_mpv_shim import conffile
from jellyfin_mpv_shim.users import UserManager, merge_twin_credentials

from tests._fake_jellyfin import FakeJellyfin, client_manager

WAN, WAN2 = "https://jf1.example.com", "https://jf2.example.com"
LAN, TAIL = "http://192.168.1.10:8096", "http://100.101.2.3:8096"


def _login(uuid, day=None, **kw):
    login = {"uuid": uuid, "Id": "SRV", "UserId": "me", "username": "izzie",
             "address": WAN, "AccessToken": "token-" + uuid}
    if day is not None:
        login["DateLastAccessed"] = "2026-11-%02dT10:00:00Z" % day
    login.update(kw)
    return login


class TheMostRecentlyUsedTest(unittest.TestCase):
    """Owner, 2026-12-12: one public address per login, and an upgrade keeps
    the most recently used one."""

    def test_its_address_and_token_are_kept_wherever_it_is_in_the_list(self):
        for days in ((20, 10), (10, 20)):
            with self.subTest(days=days):
                (kept,), mapping = merge_twin_credentials(
                    [_login("a", days[0], address=WAN),
                     _login("b", days[1], address=WAN2)])
                newest = "a" if days[0] > days[1] else "b"
                self.assertEqual(
                    ("a", {"a": WAN, "b": WAN2}[newest], "token-" + newest),
                    (kept["uuid"], kept["address"], kept["AccessToken"]))
                self.assertEqual(
                    ["token-" + ("b" if newest == "a" else "a")],
                    kept["_alt_tokens"])
                self.assertEqual({"b": "a"}, mapping)

    def test_without_a_date_on_each_the_list_says(self):
        for dates in ((20, None), (None, 10), (None, None)):
            with self.subTest(dates=dates):
                (kept,), _m = merge_twin_credentials(
                    [_login("a", dates[0], address=WAN),
                     _login("b", dates[1], address=WAN2)])
                self.assertEqual((WAN2, "token-b"),
                                 (kept["address"], kept["AccessToken"]))

    def test_a_home_and_a_public_address_are_both_kept(self):
        for a, b in itertools.permutations((10, 20)):
            (kept,), _m = merge_twin_credentials(
                [_login("a", a, address=LAN), _login("b", b, address=WAN)])
            self.assertEqual((WAN, LAN),
                             (kept["address"], kept["local_address"]))

    def test_three_logins(self):
        """Every order of the list, the same dates."""
        logins = [_login("lan", 10, address=LAN),
                  _login("old", 15, address=WAN),
                  _login("new", 20, address=WAN2)]
        for order in itertools.permutations(logins):
            (kept,), mapping = merge_twin_credentials(order)
            self.assertEqual(
                (order[0]["uuid"], WAN2, LAN, "token-new",
                 ["token-old", "token-lan"]),
                (kept["uuid"], kept["address"], kept["local_address"],
                 kept["AccessToken"], kept["_alt_tokens"]))
            self.assertEqual({o["uuid"]: order[0]["uuid"]
                              for o in order[1:]}, mapping)

    def test_what_the_user_set_on_either_survives(self):
        """Reached when only one of the pair was saved by this version."""
        first = _login("a", 10, local_address=LAN, allow_insecure_local=True)
        for order in ((first, _login("b", 20, address=WAN2)),
                      (_login("b", 20, address=WAN2), first)):
            (kept,), _m = merge_twin_credentials(order)
            self.assertEqual(
                (WAN2, LAN, True), (kept["address"], kept["local_address"],
                                    kept["allow_insecure_local"]))
        (kept,), _m = merge_twin_credentials(
            [_login("a", 10), _login("b", 20, local_address="")])
        self.assertEqual("", kept["local_address"],
                         "cleared, and now it can be filled in again")

    def test_clearing_the_home_address_is_the_newest_word_too(self):
        had = {"local_address": LAN}
        for a, b, kept_home in (
                ((10, had), (20, {"local_address": ""}), ""),
                ((20, had), (10, {"local_address": ""}), LAN),
                ((10, had), (20, {"local_address": None}), LAN),
                ((10, had), (20, {}), LAN)):
            for wan in (WAN, WAN2):
                logins = [_login("a", a[0], **a[1]),
                          _login("b", b[0], address=wan, **b[1])]
                for order in (logins, logins[::-1]):
                    with self.subTest(a=a, b=b, wan=wan):
                        (kept,), _m = merge_twin_credentials(order)
                        self.assertEqual(kept_home, kept["local_address"])

    def test_but_not_an_address_signed_in_at(self):
        """The same as signing in at home to a login whose home address was
        cleared (`_carry_routes`)."""
        (kept,), _m = merge_twin_credentials(
            [_login("a", 10, address=LAN),
             _login("b", 20, address=WAN, local_address="")])
        self.assertEqual((WAN, LAN), (kept["address"],
                                      kept["local_address"]))


class SignedInAtHomeIsConsentTest(unittest.TestCase):
    """A login signed in over the http home address is a yes to using it
    (docs/auth-headers.md section 5), merged ones included: 3.3.0 twins carry
    no answer, so without this the command line lost its home route."""

    def test_an_http_home_twin_is_a_yes(self):
        from jellyfin_mpv_shim.clients import local_route_allowed
        for order in itertools.permutations(
                (_login("a", 10, address=LAN), _login("b", 20, address=WAN))):
            (kept,), _m = merge_twin_credentials(order)
            self.assertEqual((WAN, LAN, True),
                             (kept["address"], kept["local_address"],
                              kept.get("allow_insecure_local")))
            self.assertTrue(local_route_allowed(kept))

    def test_a_twin_that_answered_keeps_its_answer(self):
        for order in itertools.permutations(
                (_login("a", 10, address=LAN),
                 _login("b", 20, address=WAN, allow_insecure_local=False))):
            (kept,), _m = merge_twin_credentials(order)
            self.assertIs(False, kept["allow_insecure_local"])

    def test_a_home_address_nobody_signed_in_at_is_still_asked(self):
        (kept,), _m = merge_twin_credentials(
            [_login("a", 10, local_address=LAN),
             _login("b", 20, address=WAN2)])
        self.assertEqual(LAN, kept["local_address"])
        self.assertNotIn("allow_insecure_local", kept)


class ALoginThatLostItsUserIdTest(unittest.TestCase):
    """The apiclient blanks `UserId` together with a token the server
    refused, and v3.3.0 could save that. Signing in to the dead one would
    sign out the other, so it has to be folded like any pair."""

    @classmethod
    def setUpClass(cls):
        """One login blanked by the apiclient itself."""
        from jellyfin_mpv_shim.clients import ClientManager
        srv = FakeJellyfin()
        try:
            with mock.patch("jellyfin_mpv_shim.conf.settings."
                            "health_check_interval", None):
                cm = ClientManager()
            client = cm.client_factory()
            client.authenticate({"Servers": [
                _login("dead", address=srv.door())]}, discover=False)
            cls.blanked = dict(
                client.auth.credentials.get_credentials()["Servers"][0],
                address=WAN2)
            cm._abandon(client)
        finally:
            srv.close()
        assert (cls.blanked["UserId"], cls.blanked["AccessToken"]) == (
            None, None), "the premise: %r" % cls.blanked

    def dead(self, **kw):
        return dict(self.blanked, **kw)

    def test_it_is_one_login_in_either_order(self):
        live = _login("live", 20)
        for order in ((live, self.dead()), (self.dead(), live)):
            (kept,), mapping = merge_twin_credentials(order)
            self.assertEqual(order[0]["uuid"], kept["uuid"])
            self.assertEqual({order[1]["uuid"]: order[0]["uuid"]}, mapping)
            self.assertEqual(("me", "token-live"),
                             (kept["UserId"], kept["AccessToken"]))
            self.assertNotIn("_alt_tokens", kept)

    def test_the_name_is_compared_without_case(self):
        """The saved name is what was typed, and the server does not mind."""
        (_kept,), mapping = merge_twin_credentials(
            [self.dead(username="Izzie"), _login("live")])
        self.assertEqual({"live": "dead"}, mapping)

    def test_when_it_is_not_clear_whose_it_is_nothing_is_merged(self):
        for label, logins in {
            "two accounts": [self.dead(), _login("x"),
                             _login("y", UserId="renamed")],
            "no name": [self.dead(username=""), _login("x", username="")],
            "another name": [self.dead(username="bob"), _login("x")],
            "another server": [self.dead(Id="OTHER"), _login("x")],
            "both blanked": [self.dead(), self.dead(uuid="dead2")],
        }.items():
            with self.subTest(label):
                out, mapping = merge_twin_credentials(logins)
                self.assertEqual({}, mapping)
                self.assertEqual(logins, out)

    def test_it_joins_a_pair(self):
        (kept,), mapping = merge_twin_credentials(
            [self.dead(), _login("a", 10, address=LAN), _login("b", 20)])
        self.assertEqual({"a": "dead", "b": "dead"}, mapping)
        self.assertEqual("token-b", kept["AccessToken"])


class EveryLaunchAgreesTest(unittest.TestCase):
    """From the file, the way a launch reads it."""

    def setUp(self):
        self.srv = FakeJellyfin()
        self.addCleanup(self.srv.close)

    def file(self):
        with open(self.users_file, encoding="utf-8") as f:
            return json.load(f)["users"][0]

    def test_a_dead_twin_stays_folded_and_its_downloads_follow(self):
        from jellyfin_mpv_shim.sync.db import COLUMNS, SyncDB

        dead = _login("dead", UserId=None, AccessToken=None, username="Izzie")
        for order in ((dead, _login("live")), (_login("live"), dead)):
            with self.subTest(first=order[0]["uuid"]):
                kept, folded = order[0]["uuid"], order[1]["uuid"]
                _cm, um = client_manager(self, {"p0": list(order)})
                path = os.path.join(os.path.dirname(self.users_file),
                                    "catalog.db")
                db = SyncDB(path)
                for item in ("i1", "i2"):
                    db.upsert(dict({c: None for c in COLUMNS}, item_id=item,
                                   status="complete", content_server_id="SRV",
                                   server_uuid={"i1": folded,
                                                "i2": kept}[item]))
                db.close()
                for _ in range(3):
                    um = UserManager()
                    um.load()
                    (login,) = self.file()["credentials"]
                    self.assertEqual(
                        (kept, "me", "token-live"),
                        (login["uuid"], login["UserId"],
                         login["AccessToken"]))
                    self.assertEqual({folded: kept}, um.merged_logins())
                    db = SyncDB(path, actor_for=um.actor_for,
                                merged_logins=um.merged_logins)
                    self.assertEqual({"i1": kept, "i2": kept}, {
                        row["item_id"]: row["server_uuid"]
                        for row in db.list()})
                    db.close()

    def test_a_login_folded_after_one_was_folded_into_it(self):
        """The map is applied one entry at a time, in no promised order."""
        client_manager(self, {"p0": [_login("b"), _login("a")]})
        saved = self.file()
        self.assertEqual({"a": "b"}, saved["merged_logins"])
        saved["credentials"].insert(0, _login("c"))
        with open(self.users_file, "w", encoding="utf-8") as f:
            json.dump({"active": "p0", "users": [saved]}, f)
        for _ in range(3):
            um = UserManager()
            um.load()
            self.assertEqual({"a": "c", "b": "c"}, um.merged_logins())

    def test_a_shader_choice_needs_no_moving(self):
        """Its key is the server's id, which a merge does not change."""
        from jellyfin_mpv_shim.shader_overrides import ShaderOverrides
        from jellyfin_mpv_shim.video_profile import VideoProfileManager

        client_manager(self, {"p0": []})
        path = conffile.get("x", ShaderOverrides.FILENAME)
        vpm = VideoProfileManager.__new__(VideoProfileManager)
        vpm._library_ids = {}
        vpm.overrides = ShaderOverrides(path)
        episode = {"Id": "e1", "SeriesId": "s1", "ServerId": "SRV"}
        vpm.overrides.set("series", vpm.scope_keys(episode)["series"],
                          "Anime")
        client_manager(self, {"p0": [_login("a"), _login("b")]})
        self.assertEqual({"b": "a"}, UserManager.merged_logins(self._um()))
        self.assertEqual("Anime", ShaderOverrides(path).get(
            "series", vpm.scope_keys(episode)["series"]))

    def _um(self):
        um = UserManager()
        um.load()
        return um


if __name__ == "__main__":
    unittest.main()
