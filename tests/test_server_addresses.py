"""#873: one saved login per account, with a local and a remote address.

The rule is docs/auth-headers.md section 5. In short: one
token per login (two logins for one account on one device id meant the server
revoked one of them), the local route is tried first, and an http local route
under an https server needs consent, a private IP literal on this machine's
subnet, and the same ServerId from that address before any token goes to it.
"""

if __name__ == "__main__":
    import os
    import sys

    sys.path.insert(0, os.path.dirname(
        os.path.dirname(os.path.abspath(__file__))))

import ipaddress
import json
import os
import shutil
import tempfile
import threading
import unittest
from unittest import mock

from jellyfin_mpv_shim import clients
from jellyfin_mpv_shim.clients import (ClientManager, address_rank,
                                       local_route_allowed, merge_addresses,
                                       routes_for)
from jellyfin_mpv_shim.sign_in import Attempt, SignInSlot
from jellyfin_mpv_shim.users import UserManager, merge_twin_credentials

CAFE = [ipaddress.ip_address("10.0.0.7")]
LAN, TAIL = "http://192.168.1.10:8096", "http://100.101.2.3:8096"
TAIL6, WAN = "http://[fd7a:115c:a1e0::5]:8096", "https://jf.example.com"


def _cred(**kw):
    base = {"uuid": "u1", "Id": "SRV", "UserId": "me",
            "address": "https://jf.example.com", "AccessToken": "t1"}
    base.update(kw)
    return base


class RouteRuleTest(unittest.TestCase):
    """The design doc's cases, as a truth table on the pure rule."""

    def test_https_server_http_lan_without_consent_is_not_tried(self):
        c = _cred(local_address="http://192.168.1.10:8096")
        self.assertFalse(local_route_allowed(c))

    def test_with_consent_any_private_address_is_used_on_any_network(self):
        """Owner, 2026-12-12: "Accept any private address that answers as
        this server". The machine's own addresses are not asked at all."""
        with mock.patch.object(clients, "get_local_ips",
                               return_value=CAFE) as mine:
            for local in (LAN, TAIL, TAIL6, "http://127.0.0.1:8096",
                          "http://[fd12::10]:8096", "http://[fe80::1]:8096"):
                with self.subTest(local=local):
                    c = _cred(local_address=local, allow_insecure_local=True)
                    self.assertEqual([local, WAN],
                                     routes_for(c, lambda u: "SRV"))
                    self.assertEqual([WAN], routes_for(c, lambda u: "OTHER"),
                                     "another server got the token")
                    c["allow_insecure_local"] = False
                    self.assertEqual([WAN], routes_for(c, lambda u: "SRV"))
            mine.assert_not_called()

    def test_consent_does_not_cover_a_public_address(self):
        for local in ("http://8.8.8.8:8096", "http://jf.tail1234.ts.net:8096",
                      "http://[2001:4860::1]:8096", "http://101.0.0.1:8096"):
            with self.subTest(local=local):
                c = _cred(local_address=local, allow_insecure_local=True)
                self.assertFalse(local_route_allowed(c))

    def test_a_lan_and_a_tailscale_address_connect_home_first(self):
        """Neither is https, so nothing is asked and nothing has changed."""
        for local, address in ((LAN, TAIL),):
            c = _cred(address=address, local_address=local)
            self.assertEqual([local, address], routes_for(
                c, lambda u: "SRV", on_lan=lambda a: False))

    def test_a_tailscale_address_that_is_off_falls_back_to_https(self):
        c = _cred(local_address=TAIL, allow_insecure_local=True)
        self.assertEqual([WAN], routes_for(c, lambda u: None))

    def test_an_address_urlparse_refuses_has_no_host(self):
        """It matches `path_regex`, so it could be typed, and saved."""
        bad = "http://[bad]:8096"
        self.assertIsNone(clients.extract_host(bad))
        self.assertEqual(2, address_rank(bad))
        for address in (WAN, "http://jf.example.com"):
            c = _cred(address=address, local_address=bad,
                      allow_insecure_local=True)
            self.assertEqual([address], routes_for(c, lambda u: None),
                             "a saved bad one took the main address with it")

    def test_a_hostname_never_counts_as_local(self):
        """Hairpin is not sufficient (owner): a name is refused whatever it
        resolves to, so no lookup is even made."""
        c = _cred(local_address="http://jf.lan:8096",
                  allow_insecure_local=True)
        with mock.patch("socket.getaddrinfo") as lookup:
            self.assertFalse(local_route_allowed(c))
            lookup.assert_not_called()

    def test_an_https_local_route_needs_no_consent(self):
        c = _cred(local_address="https://jf.lan:8920")
        self.assertTrue(local_route_allowed(c))

    def test_an_http_server_has_no_rule(self):
        c = _cred(address="http://jf.example.com",
                  local_address="http://192.168.1.10:8096")
        self.assertTrue(local_route_allowed(c))

    def test_no_local_address_is_the_old_behaviour(self):
        self.assertEqual(["https://jf.example.com"],
                         routes_for(_cred(), lambda u: "SRV"))

    def test_the_local_route_goes_first_when_it_answers_as_this_server(self):
        c = _cred(local_address="http://192.168.1.10:8096",
                  allow_insecure_local=True)
        self.assertEqual(["http://192.168.1.10:8096",
                          "https://jf.example.com"],
                         routes_for(c, lambda u: "SRV"))

    def test_a_different_server_at_that_ip_gets_no_token(self):
        """The hotel case: same private range, something else at the IP."""
        c = _cred(local_address="http://192.168.1.10:8096",
                  allow_insecure_local=True)
        probed = []

        def probe(url):
            probed.append(url)
            return "SOMEONE-ELSE"
        self.assertEqual(["https://jf.example.com"], routes_for(c, probe))
        self.assertEqual(["http://192.168.1.10:8096"], probed)

    def test_an_http_address_on_this_network_is_used_as_is(self):
        """Owner (2026-11-22): the LAN probe on the main address first; if it
        passes, that address -- a reverse proxy on the LAN is not routed
        around, and the other one is not probed."""
        c = _cred(address="http://jf.home", local_address="http://192.168.1.10:8096")
        probed = []
        self.assertEqual(["http://jf.home"], routes_for(c, lambda u: probed.append(u) or "SRV",
            on_lan=lambda a: True))
        self.assertEqual(["http://jf.home"], probed)

    def test_an_http_address_off_this_network_tries_local_first(self):
        c = _cred(address="http://jf.example.com",
                  local_address="http://192.168.1.10:8096")
        self.assertEqual(["http://192.168.1.10:8096", "http://jf.example.com"],
                         routes_for(c, lambda u: "SRV",
                                    on_lan=lambda a: False))

    def test_an_https_address_on_this_network_always_wins(self):
        """Split-horizon DNS: the https name resolves to the LAN at home, so
        it is used even with consent to the http local route."""
        c = _cred(local_address="http://192.168.1.10:8096",
                  allow_insecure_local=True)
        self.assertEqual(["https://jf.example.com"],
                         routes_for(c, lambda u: "SRV",
                                    on_lan=lambda a: True))

    def test_a_name_that_will_not_resolve_is_not_on_the_lan(self):
        c = _cred(address="http://jf.example.com",
                  local_address="http://192.168.1.10:8096")
        self.assertEqual(["http://192.168.1.10:8096", "http://jf.example.com"],
                         routes_for(c, lambda u: "SRV",
                                    on_lan=lambda a: None))

    def test_nothing_answering_falls_back_to_remote(self):
        c = _cred(local_address="https://jf.lan:8920")
        self.assertEqual(["https://jf.example.com"],
                         routes_for(c, lambda u: None))

    def test_a_probe_that_raises_is_no_answer(self):
        c = _cred(local_address="https://jf.lan:8920")

        def boom(url):
            raise OSError("down")
        self.assertEqual(["https://jf.example.com"], routes_for(c, boom))


class MergeAddressesTest(unittest.TestCase):
    def test_a_lan_literal_added_beside_a_name_becomes_local(self):
        self.assertEqual(("https://jf.example.com", "http://192.168.1.10:8096"),
                         merge_addresses("https://jf.example.com", None,
                                         "http://192.168.1.10:8096"))

    def test_a_name_added_beside_a_lan_literal_becomes_the_address(self):
        """Design case 4: whichever came first."""
        self.assertEqual(("https://jf.example.com", "http://192.168.1.10:8096"),
                         merge_addresses("http://192.168.1.10:8096", None,
                                         "https://jf.example.com"))

    def test_two_names_keep_the_newer(self):
        self.assertEqual(("https://b.example.com", None),
                         merge_addresses("https://a.example.com", None,
                                         "https://b.example.com"))

    def test_the_ranks(self):
        """In the order they were signed in to, and what is kept."""
        for signed_in, kept in (
                ((LAN, TAIL), (TAIL, LAN)), ((TAIL, LAN), (TAIL, LAN)),
                ((LAN, TAIL6), (TAIL6, LAN)),
                ((WAN, LAN), (WAN, LAN)), ((LAN, WAN), (WAN, LAN)),
                ((WAN, TAIL), (WAN, TAIL)), ((TAIL, WAN), (WAN, TAIL)),
                ((WAN, LAN, TAIL), (WAN, TAIL)),
                ((WAN, TAIL, LAN), (WAN, LAN)),
                ((LAN, TAIL, WAN), (WAN, TAIL)),
                ((TAIL, LAN, WAN), (WAN, TAIL)),
                ((WAN, "https://[fd12::10]"), (WAN, "https://[fd12::10]")),
                (("https://[fd12::10]", WAN), (WAN, "https://[fd12::10]")),
        ):
            with self.subTest(signed_in=signed_in):
                address, local = signed_in[0], None
                for new in signed_in[1:]:
                    address, local = merge_addresses(address, local, new)
                self.assertEqual(kept, (address, local))
                creds = [_cred(uuid=str(i), address=a)
                         for i, a in enumerate(signed_in)]
                out, _m = merge_twin_credentials(creds)
                self.assertEqual([kept], [(c["address"], c["local_address"])
                                          for c in out], "at load")

    def test_independent_of_the_network_it_runs_on(self):
        with mock.patch.object(clients, "get_local_ips", return_value=CAFE):
            self.assertEqual(
                ("https://jf.example.com", "http://192.168.1.10:8096"),
                merge_addresses("https://jf.example.com", None,
                                "http://192.168.1.10:8096"))


class TwinMergeTest(unittest.TestCase):
    A = {"uuid": "a", "Id": "SRV", "UserId": "me",
         "address": "https://a.example.com", "AccessToken": "old"}
    B = {"uuid": "b", "Id": "SRV", "UserId": "me",
         "address": "https://b.example.com", "AccessToken": "new"}
    OTHER = {"uuid": "c", "Id": "SRV", "UserId": "someone",
             "address": "https://a.example.com", "AccessToken": "x"}

    def test_the_reporters_pair_folds_into_the_first_uuid(self):
        out, mapping = merge_twin_credentials([self.A, self.B, self.OTHER])
        self.assertEqual(["a", "c"], [c["uuid"] for c in out])
        self.assertEqual({"b": "a"}, mapping)
        kept = out[0]
        # the newer login's token leads; the other is a spare
        self.assertEqual("new", kept["AccessToken"])
        self.assertEqual(["old"], kept["_alt_tokens"])

    def test_a_single_login_is_untouched(self):
        out, mapping = merge_twin_credentials([self.A, self.OTHER])
        self.assertEqual({}, mapping)
        self.assertNotIn("_alt_tokens", out[0])

    def _users_file(self, tmp, creds):
        path = os.path.join(tmp, "users.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"active": "p0", "users": [{
                "id": "p0", "name": "P", "device_id": "dev",
                "last_server": "b", "credentials": creds}]}, f)
        return path

    def test_three_loads_agree_and_the_map_is_kept(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        path = self._users_file(tmp, [self.A, self.B])
        seen, on_disk = [], []
        with mock.patch("jellyfin_mpv_shim.users.conffile.get",
                        side_effect=lambda app, f, create=False:
                        os.path.join(tmp, f)):
            for _ in range(3):
                um = UserManager()
                um.load()
                creds = um.credentials_for_active()
                seen.append(([c["uuid"] for c in creds],
                             um.merged_logins(), um.get_last_server()))
                with open(path, encoding="utf-8") as f:
                    user = json.load(f)["users"][0]
                on_disk.append(([c["uuid"] for c in user["credentials"]],
                                user.get("merged_logins"), user["last_server"]))
        self.assertEqual([(["a"], {"b": "a"}, "a")] * 3, seen)
        # Merging the same pair afresh at every launch looks the same above.
        self.assertEqual(seen, on_disk)


class ConnectRoutesTest(unittest.TestCase):
    """`_authenticate_routes` against a fake apiclient."""

    def _manager(self, answers):
        """``answers``: {(address, token): signed_in}. Records attempts."""
        cm = ClientManager.__new__(ClientManager)
        attempts = []

        def factory():
            client = mock.Mock()
            client.auth.API.get_public_info.return_value = {"Id": "SRV"}

            def authenticate(state, discover=False):
                server = state["Servers"][0]
                attempts.append((server["address"], server["AccessToken"]))
                ok = answers.get((server["address"], server["AccessToken"]))
                # The apiclient's 401 path blanks the token on the dict it
                # was handed (http.py revoke_token).
                if not ok:
                    server["AccessToken"] = None
                return {"State": clients.CONNECTION_STATE[
                    "SignedIn" if ok else "Unavailable"]}
            client.authenticate.side_effect = authenticate
            return client
        cm.client_factory = factory
        cm._abandon = lambda client: None
        cm._probe_server_id = lambda url: "SRV"
        # Off the LAN, so the local route is in play; and no real DNS.
        patcher = mock.patch.object(clients, "resolved_host_is_private",
                                    return_value=False)
        patcher.start()
        self.addCleanup(patcher.stop)
        return cm, attempts

    def test_local_first_then_remote_and_the_saved_token_survives(self):
        cred = _cred(address="http://jf.example.com",
                     local_address="http://192.168.1.10:8096")
        cm, attempts = self._manager({("http://jf.example.com", "t1"): True})
        client, failed, repaired, tried = cm._authenticate_routes(cred)
        self.assertIsNotNone(client)
        self.assertEqual(["http://192.168.1.10:8096",
                          "http://jf.example.com"], tried)
        self.assertEqual([("http://192.168.1.10:8096", "t1"),
                          ("http://jf.example.com", "t1")], attempts)
        self.assertEqual("t1", cred["AccessToken"],
                         "a refused first route wiped the saved token")

    def test_a_merged_logins_spare_token_is_kept_when_it_is_the_live_one(self):
        cred = _cred(AccessToken="new", _alt_tokens=["old"])
        cm, _attempts = self._manager({("https://jf.example.com", "old"): True})
        client, _f, repaired, _r = cm._authenticate_routes(cred)
        self.assertIsNotNone(client)
        self.assertTrue(repaired)
        self.assertEqual("old", cred["AccessToken"])
        self.assertNotIn("_alt_tokens", cred)

    def test_the_saved_login_is_never_the_dict_the_apiclient_gets(self):
        """Handed the saved credential, a local success rewrote its address
        to the local route, and a run where nothing answered left its token
        blanked by the apiclient's 401 path."""
        cred = _cred(address="http://jf.example.com",
                     local_address="http://192.168.1.10:8096")
        cm, _a = self._manager({("http://192.168.1.10:8096", "t1"): True})
        _c, _f, _r, tried = cm._authenticate_routes(cred)
        self.assertEqual(["http://192.168.1.10:8096"], tried)
        self.assertEqual("http://jf.example.com", cred["address"])
        cm, _a = self._manager({})
        cm._authenticate_routes(cred)
        self.assertEqual("t1", cred["AccessToken"])

    def test_nothing_answers(self):
        cm, _attempts = self._manager({})
        client, failed, repaired, tried = cm._authenticate_routes(_cred())
        self.assertIsNone(client)
        self.assertIsNotNone(failed)
        self.assertEqual([_cred()["address"]], tried)


class SignInMergeTest(unittest.TestCase):
    """A second address for an account this profile already has replaces
    that login in place rather than adding a second one (#873)."""

    def _cm(self, existing):
        cm = ClientManager.__new__(ClientManager)
        cm.credentials = [dict(c) for c in existing]
        cm.clients = {}
        cm.usernames = {}
        cm._client_lock = threading.RLock()
        cm._switch_lock = threading.RLock()
        cm._removed_uuids = set()
        cm.sign_ins = SignInSlot()
        cm._connecting = set()
        cm._connect_over = threading.Condition(cm._client_lock)
        cm.connect_client = mock.Mock(return_value=True)
        cm._disconnect_client = mock.Mock()
        cm.save_credentials = mock.Mock()
        cm._local_address_offer = lambda client, server: None
        return cm

    def _authed(self, address, token="new"):
        client = mock.Mock()
        client.auth.credentials.get_credentials.return_value = {"Servers": [
            {"Id": "SRV", "UserId": "me", "address": address,
             "AccessToken": token}]}
        return client

    def test_the_second_address_is_the_same_login(self):
        cm = self._cm([_cred(uuid="kept", address="https://jf.example.com")])
        with mock.patch("jellyfin_mpv_shim.clients.userManager") as um:
            um.active_id = "p0"
            self.assertTrue(cm._finalize_login(
                self._authed("http://192.168.1.10:8096"), "me",
                Attempt("p0")))
        self.assertEqual(1, len(cm.credentials))
        cred = cm.credentials[0]
        self.assertEqual("kept", cred["uuid"])
        self.assertEqual("https://jf.example.com", cred["address"])
        self.assertEqual("http://192.168.1.10:8096", cred["local_address"])
        self.assertEqual("new", cred["AccessToken"])
        # the old client holds a token the server has just revoked
        cm._disconnect_client.assert_called_once_with(uuid="kept")

    def test_a_typed_lan_or_loopback_address_gets_no_offer(self):
        """The design's rule: an address typed as a private IP literal is
        already the local route. Offering the server's LocalAddress beside it
        routed around whatever the user pointed at (the e2e relay, found by
        gate plan1121-g3)."""
        cm = ClientManager.__new__(ClientManager)
        cm._probe_server_id = lambda url: "SRV"
        client = mock.Mock()
        client.auth.API.get_public_info.return_value = {
            "Id": "SRV", "LocalAddress": "http://127.0.0.1:8096"}
        server = {"Id": "SRV", "address": "http://127.0.0.1:35657"}
        self.assertIsNone(cm._local_address_offer(client, server))
        for address in (WAN, TAIL):
            server = {"Id": "SRV", "address": address}
            self.assertEqual("http://127.0.0.1:8096",
                             cm._local_address_offer(client, server))

    def test_a_reauth_keeps_the_local_route_and_consent(self):
        cm = self._cm([_cred(uuid="kept", local_address="http://192.168.1.10:8096",
                             allow_insecure_local=True)])
        with mock.patch("jellyfin_mpv_shim.clients.userManager") as um:
            um.active_id = "p0"
            self.assertTrue(cm._finalize_login(
                self._authed("http://192.168.1.10:8096"), "me",
                Attempt("p0"), dialled="http://192.168.1.10:8096",
                replacing_uuid="kept"))
        cred = cm.credentials[0]
        self.assertEqual("https://jf.example.com", cred["address"],
                         "signing in over the local route lost the remote")
        self.assertEqual("http://192.168.1.10:8096", cred["local_address"])
        self.assertTrue(cred["allow_insecure_local"])


class SaveLocalAddressTest(unittest.TestCase):
    def test_one_that_is_no_address_is_refused(self):
        cm = ClientManager.__new__(ClientManager)
        cm._switch_lock = threading.RLock()
        cm.sign_ins = SignInSlot()
        cm.credentials = [_cred()]
        cm._probe_server_id = mock.Mock()
        cm.save_credentials = mock.Mock()
        self.assertEqual((False, None),
                         cm.set_local_address("u1", "http://[bad]:8096"))
        self.assertNotIn("local_address", cm.credentials[0])
        cm.save_credentials.assert_not_called()


class CatalogRemapTest(unittest.TestCase):
    def test_rows_under_a_folded_login_follow_it(self):
        from jellyfin_mpv_shim.sync.db import SyncDB

        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        path = os.path.join(tmp, "catalog.db")
        db = SyncDB(path)
        from jellyfin_mpv_shim.sync.db import COLUMNS
        row = {c: None for c in COLUMNS}
        row.update(item_id="i1", server_uuid="b", status="complete",
                   content_server_id="SRV")
        db.upsert(row)
        # A queued position in the pre-actor shape: only the login says who.
        db._conn.execute("INSERT INTO pending_playstate (server_uuid, item_id,"
                         " position_ticks, played, created_at) VALUES"
                         " ('b', 'i1', 50, 0, 1)")
        db._conn.execute("INSERT INTO playlists (playlist_id, server_id,"
                         " server_uuid, name, added_at) VALUES"
                         " ('p1', 'SRV', 'b', 'x', 1)")
        db._conn.commit()
        db.close()
        actors = {"a": ("SRV", "me")}
        for _ in range(3):
            db = SyncDB(path, actor_for=actors.get,
                        merged_logins=lambda: {"b": "a"})
            rows = {t: [r[0] for r in db._conn.execute(
                "SELECT server_uuid FROM %s" % t)]
                for t in ("downloads", "pending_playstate", "playlists")}
            pending = db._conn.execute(
                "SELECT server_id, user_id FROM pending_playstate").fetchall()
            pending = [tuple(r) for r in pending]
            db.close()
            self.assertEqual({"downloads": ["a"], "pending_playstate": ["a"],
                              "playlists": ["a"]}, rows)
            self.assertEqual([("SRV", "me")], pending,
                             "the queued position was not attributed")


class LocalAddressDialogTest(unittest.TestCase):
    """Settings > Servers > Local Address (#873)."""

    def setUp(self):
        from jellyfin_mpv_shim.mpvtk_browser.app import MpvtkBrowser
        from tests._shell_harness import FakeController, FakeSource, _SyncPool

        self.calls = []
        ctl = FakeController()
        ctl.set_local_address = lambda u, local, allow: (
            self.calls.append((u, local, allow)) or (True, "answered"))
        self.b = MpvtkBrowser(app=None, source=FakeSource(), controller=ctl)
        self.b._pool = _SyncPool()

    def _open(self, address):
        self.b._open_local_address({"uuid": "u1", "address": address,
                                    "local_address": "",
                                    "allow_insecure_local": False})
        return self._scene()

    def _scene(self):
        from tests._shell_harness import build_scene
        return build_scene(self.b, (1280, 720))

    def test_an_https_server_offers_the_consent_and_saves_it(self):
        _nodes, h = self._open("https://jf.example.com")
        h["la-addr"]["change"]("http://192.168.1.10:8096")
        h["la-insecure"]["click"]()
        nodes, h = self._scene()
        self.assertIn("\u2713", [n.get("text") for n in nodes
                                 if n.get("text")],
                      "the consent box did not repaint as ticked")
        h["la-ok"]["click"]()
        self.assertEqual([("u1", "http://192.168.1.10:8096", True)],
                         self.calls)

    def test_ticking_the_box_repaints_it(self):
        """mpvtk does not move a Checkbox by itself, and a test that builds
        the next scene anyway cannot see that nobody asked for one."""
        _nodes, h = self._open("https://jf.example.com")
        for _ in range(3):
            with mock.patch.object(self.b, "invalidate") as invalidate:
                h["la-insecure"]["click"]()
            invalidate.assert_called()

    def test_an_http_server_has_no_consent_to_give(self):
        from tests._shell_harness import ids
        nodes, _h = self._open("http://jf.example.com")
        self.assertIn("la-addr", ids(nodes))
        self.assertNotIn("la-insecure", ids(nodes))

if __name__ == "__main__":
    unittest.main()
