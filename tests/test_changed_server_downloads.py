"""What "Try Anyway" does to downloads: what removing the server and adding
it again does, and no more.

Owner, 2026-12-13: "It logs them in ... usual download orphan rules should
apply. I don't want to turn this into a special case as the download manager
code has been very error-prone in the past." So nothing under `sync/` knows
about it; these hold because the login names the new server.
"""

if __name__ == "__main__":
    import os
    import sys

    sys.path.insert(0, os.path.dirname(
        os.path.dirname(os.path.abspath(__file__))))

import os
import tempfile
import unittest
from unittest import mock

from jellyfin_mpv_shim import users
from jellyfin_mpv_shim.mpvtk_browser.repository import OfflineLibrarySource
from jellyfin_mpv_shim.sync import manager as sync_manager
from jellyfin_mpv_shim.sync.db import SyncDB

from tests.test_playlist_offline import FakeClient, pl_item
from tests.test_sign_ins import _Case as _SignInCase


class _Items:
    def __init__(self, dto):
        self.dto = dto

    def get_item(self, *_args, **_kw):
        return self.dto

    def __getattr__(self, _name):
        return lambda *a, **k: {}


class AfterTryAnywayTest(_SignInCase):

    def setUp(self):
        super().setUp()
        patcher = mock.patch.object(users, "userManager", self.um)
        patcher.start()
        self.addCleanup(patcher.stop)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.sync = sync_manager.SyncManager()
        self.sync.root = tmp.name
        self.sync.db = SyncDB(os.path.join(tmp.name, "c.db"),
                              actor_for=self.um.actor_for,
                              merged_logins=self.um.merged_logins)
        self.addCleanup(self.sync.db.close)
        self.sync.get_clients = lambda: self.cm.clients
        self.sync.get_client = self.cm.clients.get
        self.sync._notify_change = lambda: None
        self.sync.credential_client = self.cm.credential_client

        self.assertTrue(self.cm.connect_client(self.cm.credentials[0]))
        for item in ("held", "queued"):
            self.ask_for(item, "SRV")
        path = os.path.join(tmp.name, "held.mkv")
        with open(path, "wb") as f:
            f.write(b"0" * 100)
        self.sync.db.update("held", status="complete", file_path=path,
                            downloaded_bytes=100)
        self.assertTrue(self.sync.is_complete("held", "saved"))

        self.srv.id = "NEW"
        self.cm._disconnect_client(uuid="saved")
        self.assertFalse(self.cm.connect_client(self.cm.credentials[0]))
        self.assertTrue(self.cm.connect_client(self.cm.credentials[0],
                                               server_id="NEW"))

    def ask_for(self, item, server):
        dto = dict(pl_item(item), ServerId=server)
        self.sync.get_client = lambda uuid: FakeClient(_Items(dto))
        try:
            return self.sync.enqueue("saved", item, "Movie")
        finally:
            self.sync.get_client = self.cm.clients.get

    def test_a_new_download_runs(self):
        for n in range(3):
            item = "new%d" % n
            self.ask_for(item, "NEW")
            row = dict(self.sync.db.get(item))
            self.assertIs(self.cm.clients["saved"],
                          self.sync._client_for_row(row))
            self.assertIsNone(self.sync.waiting_for(row))

    def test_the_old_copy_is_kept_and_not_called_this_servers(self):
        self.assertFalse(self.sync.is_complete("held", "saved"))
        self.assertTrue(os.path.exists(self.sync.db.get("held")["file_path"]))
        source = OfflineLibrarySource(
            self.sync.db.path, actor_on=self.um.actor_on,
            server_name=self.um.server_name_for)
        self.assertTrue(source.get_libraries("offline"))
        self.assertIsNotNone(source.get_item("offline", "held"))

    def test_the_same_item_collides_until_the_old_copy_is_deleted(self):
        for item in ("held", "queued"):
            for _ in range(3):
                with self.assertRaises(sync_manager.DownloadCollision):
                    self.ask_for(item, "NEW")
            self.assertTrue(self.sync.delete(item_id=item))
            self.assertTrue(self.ask_for(item, "NEW"))
            self.assertEqual("NEW",
                             self.sync.db.get(item)["content_server_id"])

    def test_the_old_queue_asks_the_new_server_nothing(self):
        self.srv.seen.clear()
        for _ in range(3):
            self.assertIsNone(self.sync._client_for_row(
                dict(self.sync.db.get("queued"))))
        self.assertEqual([], self.srv.seen)


class AnotherPersonReplacesTheLoginTest(_SignInCase):
    """Another account signing in replaces the profile's login under a fresh
    uuid (owner, 2026-12-19). The catalog attributes by account, (ServerId,
    UserId): through alice, bob, then alice again, the download stays filed
    as alice's request, no watched state lands on bob, and her unsent mark is
    sent as her and never as bob. Listing is not per account: the copy is on
    the machine and the offline library shows it to whoever is signed in to
    that server (docs/offline-sync.md, the shared-machine rules)."""

    def setUp(self):
        super().setUp()
        patcher = mock.patch.object(users, "userManager", self.um)
        patcher.start()
        self.addCleanup(patcher.stop)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.sync = sync_manager.SyncManager()
        self.sync.root = tmp.name
        self.sync.db = SyncDB(os.path.join(tmp.name, "c.db"),
                              actor_for=self.um.actor_for,
                              merged_logins=self.um.merged_logins)
        self.addCleanup(self.sync.db.close)
        self.sync.get_clients = lambda: self.cm.clients
        self.sync.get_client = self.cm.clients.get
        self.sync._notify_change = lambda: None
        self.sync.credential_client = self.cm.credential_client
        self.assertTrue(self.cm.connect_client(self.cm.credentials[0]))
        self.ask_for("held", "SRV")
        path = os.path.join(tmp.name, "held.mkv")
        with open(path, "wb") as f:
            f.write(b"0" * 100)
        self.sync.db.update("held", status="complete", file_path=path,
                            downloaded_bytes=100)

    def ask_for(self, item, server):
        uuid = self.cm.credentials[0]["uuid"]
        dto = dict(pl_item(item), ServerId=server)
        self.sync.get_client = lambda _uuid: FakeClient(_Items(dto))
        try:
            return self.sync.enqueue(uuid, item, "Movie")
        finally:
            self.sync.get_client = self.cm.clients.get

    def sent_as(self):
        """Whose token every request naming the item went out with."""
        return {self.srv.tokens.get(token, ("?",))[0]
                for _door, path, token in self.srv.seen if "held" in path}

    def check_still_alices(self, step):
        row = self.sync.db.get("held")
        self.assertEqual(("SRV", "id-alice"), (row["requested_server_id"],
                                               row["requested_user_id"]),
                         step)
        self.assertFalse(self.sync.db.userdata("held", actor=("SRV", "id-bob"))
                         .get("played"), step)
        source = OfflineLibrarySource(
            self.sync.db.path, actor_on=self.um.actor_on,
            server_name=self.um.server_name_for)
        self.assertIsNotNone(source.get_item("offline", "held"), step)

    def test_alices_download_and_mark_stay_hers(self):
        self.sync.db.upsert_playstate("held", actor=("SRV", "id-alice"),
                                      played=True, deliberate=True)
        self.check_still_alices("alice")
        uuids = [self.cm.credentials[0]["uuid"]]
        for who in ("bob", "alice"):
            self.srv.seen.clear()
            new, reason = self.cm.reauthenticate(uuids[-1], who, "pw")
            self.assertIsNone(reason)
            uuids.append(new)
            self.wait(lambda: list(self.cm.clients) == [new], "connected")
            self.sync._sync_playstate()
            self.check_still_alices(who)
            if who == "bob":
                self.assertEqual(set(), self.sent_as(), "sent as bob")
                self.assertEqual(1, len(self.sync.db.list_playstate()),
                                 "alice's mark is still owed")
            else:
                self.assertEqual({"id-alice"}, self.sent_as())
                self.assertEqual([], self.sync.db.list_playstate())
        self.assertEqual(3, len(set(uuids)))


if __name__ == "__main__":
    unittest.main()
