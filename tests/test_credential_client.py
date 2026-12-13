"""clientManager.credential_client -- D2's client, built from a saved
credential alone.

Izzie, 2026-09-26: "it doesn't need a websocket connection or posted session
capabilities, just a credential." So what is pinned is: every profile is
searched (the person who queued a download is, by definition, not the active
profile); only the exact (ServerId, UserId) pair matches; the session starts
without a websocket; and it is not registered where the rest of the app looks
for clients.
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
from unittest import mock

sys.argv = [sys.argv[0]]

import jellyfin_mpv_shim.clients as clients  # noqa: E402
from tests._fake_jellyfin import FakeJellyfin, client_manager  # noqa: E402


class _Client:
    def __init__(self):
        # Whoever the test's logins say lives there.
        self.auth = mock.Mock()
        self.auth.API.get_public_info = lambda address, session: {
            "Id": {"http://srv": "SRV", "http://other": "OTHER"}[address]}
        self.auth_args = None
        self.started = []
        self.logged_in = False
        self.config = mock.Mock()
        self.config.auth = lambda *a: setattr(self, "auth_args", a)

    def start(self, websocket=True, keep_alive=True):
        self.started.append(websocket)

    def stop(self):
        pass


PROFILES = [
    {"id": "p-alice", "name": "Alice", "device_id": "d-a", "credentials": [
        {"uuid": "login-a", "Id": "SRV", "UserId": "alice",
         "AccessToken": "tok-a", "address": "http://srv"}]},
    {"id": "p-bob", "name": "Bob", "device_id": "d-b", "credentials": [
        {"uuid": "login-b", "Id": "SRV", "UserId": "bob",
         "AccessToken": "tok-b", "address": "http://srv"},
        {"uuid": "login-c", "Id": "OTHER", "UserId": "alice",
         "AccessToken": "tok-c", "address": "http://other"}]},
]


class CredentialClientTest(unittest.TestCase):
    def setUp(self):
        from jellyfin_mpv_shim.users import userManager
        for attr, value in (("users", PROFILES), ("active_id", "p-bob")):
            p = mock.patch.object(userManager, attr, value)
            p.start()
            self.addCleanup(p.stop)
        self.cm = clients.ClientManager.__new__(clients.ClientManager)
        self.cm.clients = {}
        self.made = []

        def factory():
            c = _Client()
            self.made.append(c)
            return c

        self.cm.client_factory = factory

    def test_a_login_is_named_by_the_profile_that_holds_it(self):
        """What the Downloads screen says a waiting download waits for."""
        from jellyfin_mpv_shim.users import userManager
        self.assertEqual("Alice", userManager.profile_name_for("SRV", "alice"))
        self.assertEqual("Bob", userManager.profile_name_for("OTHER", "alice"))
        self.assertIsNone(userManager.profile_name_for("SRV", "carol"))

    def test_an_inactive_profiles_credential_is_found_and_used(self):
        uuid, client = self.cm.credential_client("SRV", "alice")
        self.assertEqual("login-a", uuid)
        self.assertEqual(("http://srv", "alice", "tok-a"),
                         client.auth_args[:3])

    def test_no_websocket_and_nothing_registered(self):
        _uuid, client = self.cm.credential_client("SRV", "alice")
        self.assertEqual([False], client.started)
        self.assertEqual({}, self.cm.clients,
                         "a credential client leaked into the app's clients")

    def test_only_the_exact_person_on_the_exact_server(self):
        self.assertEqual("login-c",
                         self.cm.credential_client("OTHER", "alice")[0])
        self.assertIsNone(self.cm.credential_client("SRV", "carol"))
        self.assertIsNone(self.cm.credential_client("NOPE", "alice"))
        self.assertEqual(1, len(self.made),
                         "a client was built for a person with no credential")


class ItSignsInLikeAConnectTest(unittest.TestCase):
    """A login with spare tokens or two addresses, against a server that
    answers (`_fake_jellyfin`). Bob's profile is not the active one."""

    def setUp(self):
        self.srv = FakeJellyfin()
        self.addCleanup(self.srv.close)
        self.home = self.srv.door()
        self.remote = self.srv.door("localhost")
        self.token = self.srv.issue("bob", "dev-p1")

    def manager(self, active="p0", p0=(), **kw):
        login = dict({"uuid": "bobs", "Id": "SRV", "UserId": "id-bob",
                      "username": "bob", "Name": "Home",
                      "address": self.remote, "AccessToken": self.token},
                     **kw)
        profiles = {"p0": [dict(login, **other) for other in p0],
                    "p1": [login]}
        if active == "p1":
            profiles = {"p1": [login], "p0": []}
        self.cm, self.um = client_manager(self, profiles)
        return self.cm

    def client(self):
        uuid, client = self.cm.credential_client("SRV", "id-bob")
        self.addCleanup(self.cm._abandon, client)
        self.assertEqual("bobs", uuid)
        self.assertEqual({}, self.cm.clients)
        return client

    def fetches(self, client):
        return client.jellyfin.get_item("i1")

    def test_a_spare_token_that_works_is_used_and_saved(self):
        for active in ("p0", "p1"):
            with self.subTest(active=active):
                self.manager(active, AccessToken="dead",
                             _alt_tokens=["dead too", self.token])
                for _ in range(3):
                    self.assertTrue(self.fetches(self.client()))
                    saved = self.um.credentials_of("p1")[0]
                    self.assertEqual(self.token, saved["AccessToken"])
                    self.assertNotIn("_alt_tokens", saved)
                    # ...and whatever saves next does not undo it.
                    self.cm.save_credentials()
                self.assertEqual([], self.um.credentials_of("p0"))

    def test_the_second_address_when_the_first_fails_after_answering(self):
        """Answers who it is, and then fails every request that matters."""
        self.manager(local_address=self.home)
        home = int(self.home.rsplit(":", 1)[1])
        self.srv.broken, self.srv.broken_door = 502, home
        client = self.client()
        self.assertTrue(self.fetches(client))
        self.assertEqual(self.remote, client.config.data["auth.server"])

    def test_the_home_address_is_probed_once(self):
        self.manager(local_address=self.home)
        self.client()
        home = int(self.home.rsplit(":", 1)[1])
        self.assertEqual(1, [(door, path) for door, path, token
                             in self.srv.seen if token is None].count(
                                 (home, "/system/info/public")) - 1,
                         "one probe, and the sign-in's own question")

    def test_one_token_and_one_address_asks_only_who_it_is(self):
        self.manager()
        self.client()
        self.assertEqual([("/system/info/public", None)],
                         [(path, token) for _d, path, token in self.srv.seen])

    def test_another_server_at_the_address_gets_no_token(self):
        self.manager()
        self.srv.id = "REINSTALLED"
        for _ in range(3):
            self.assertEqual(("bobs", None),
                             self.cm.credential_client("SRV", "id-bob"))
        self.assertEqual({None}, {t for _d, _p, t in self.srv.seen})

    def test_a_server_that_is_down_is_not_a_login_that_is_gone(self):
        """None would list the download as waiting for a sign-in."""
        self.manager(address="http://localhost:1", _alt_tokens=["other"])
        for _ in range(3):
            self.assertEqual(("bobs", None),
                             self.cm.credential_client("SRV", "id-bob"))
        self.assertEqual(
            (self.token, ["other"]),
            tuple(self.um.credentials_of("p1")[0][k]
                  for k in ("AccessToken", "_alt_tokens")))

    def test_a_refused_token_still_gets_its_client(self):
        """Its 401 is what lists the download as waiting for a sign-in."""
        self.manager(AccessToken="dead")
        for _ in range(3):
            self.assertIsNotNone(self.client())

    def test_a_second_login_is_tried_when_the_first_cannot_be_now(self):
        """Two profiles signed in as the same person. (In one profile they
        would be one login.)"""
        self.manager(p0=[{"uuid": "gone", "address": "http://localhost:1"}])
        self.client()


if __name__ == "__main__":
    unittest.main()
