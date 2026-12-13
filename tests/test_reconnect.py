"""What a connect uses, and how a changed login gets to use the change.

docs/architecture.md section 7.2. Like `test_sign_ins`, this talks to
`_fake_jellyfin.FakeJellyfin` over a socket through the real apiclient.
"""

if __name__ == "__main__":
    import os
    import sys

    sys.path.insert(0, os.path.dirname(
        os.path.dirname(os.path.abspath(__file__))))

import threading
import unittest
from unittest import mock

from jellyfin_mpv_shim import clients, users
from jellyfin_mpv_shim.conf import settings
from jellyfin_mpv_shim.constants import (CONNECT_SIGNED_OUT,
                                         CONNECT_UNREACHABLE, LOCAL_ANSWERED)
from jellyfin_mpv_shim.mpvtk_browser.gateway import PlayerGateway, deps

from tests._fake_jellyfin import InBackground
from tests.test_sign_ins import _Case as _SignInCase

NOBODY = "http://localhost:1"       # a name, so public; nothing listens


class _Case(_SignInCase):
    def setUp(self):
        super().setUp()
        patcher = mock.patch.object(deps, "clientManager", self.cm)
        patcher.start()
        self.addCleanup(patcher.stop)

    def route(self):
        """The address the registered client is on, or None."""
        client = self.cm.clients.get("saved")
        return client and client.config.data["auth.server"]

    def connect_again(self):
        self.cm._disconnect_client(uuid="saved")
        return self.cm.connect_client(self.cm.credentials[0])

    def hold_connects(self):
        """Every connect stops at its first authenticated request until the
        event returned is set."""
        self.srv.held.clear()
        release = self.srv.hold["connect"] = threading.Event()
        return release


class _Wait(threading.Event):
    """`_stop_event` for the verifier: never sleeps, and calls back with how
    many waits there have been. Says "stopping" once there were too many."""

    def __init__(self, on_wait):
        super().__init__()
        self.count = 0
        self.on_wait = on_wait

    def wait(self, timeout=None):
        self.count += 1
        self.on_wait(self.count)
        return self.count > 12 or self.is_set()


class ASwitchWhileAConnectIsOwedTest(_Case):
    """The caller read its login before the switch. Three times each, because
    a switch there and back makes the same uuid valid again."""

    def switching(self, run):
        for _ in range(3):
            self.cm.switch_user("p0")
            self.assertEqual(["saved"], list(self.cm.clients),
                             "the premise: connected before the switch")
            run()
            self.assertEqual("p1", self.um.active_id)
            self.assertEqual({}, self.cm.clients,
                             "p0's server is connected while p1 is active")

    def verifier(self, switch_at, broken=0):
        def run():
            def on_wait(n):
                self.srv.broken = 500 if n < broken else None
                if n == switch_at:
                    self.cm.switch_user("p1")
            before, self.cm._stop_event = self.cm._stop_event, _Wait(on_wait)
            self.cm._is_session_live = lambda client, server=None: False
            self.cm.validate_client = lambda client, dry_run=False: True
            try:
                self.cm._verify_connected(self.cm.clients["saved"],
                                          self.cm.credentials[0])
            finally:
                self.cm._stop_event = before
        self.switching(run)

    def test_the_verifiers_second_between_two_tries(self):
        self.verifier(switch_at=1)

    def test_the_verifiers_backoff(self):
        self.verifier(switch_at=5, broken=5)

    def test_saving_an_address(self):
        def run():
            self.cm.on_servers_changed = lambda: (
                setattr(self.cm, "on_servers_changed", lambda: None),
                self.cm.switch_user("p1"))
            self.cm.set_local_address("saved", self.home)
        self.switching(run)

    def test_a_retry(self):
        def run():
            def validate(client, dry_run=False, server=None):
                self.cm._disconnect_client(uuid="saved")
                self.cm.switch_user("p1")
            self.cm.validate_client = validate
            PlayerGateway().retry_server("saved")
        self.switching(run)

    def test_a_connect_begun_while_the_switch_empties_the_registry(self):
        """Nothing stops a client registered after that."""
        stop_all = self.cm.stop_all_clients

        def run():
            saved = self.cm.credentials[0]

            def stopping():
                stop_all()
                self.cm.connect_client(saved)
            self.cm.stop_all_clients = stopping
            try:
                self.cm.switch_user("p1")
            finally:
                self.cm.stop_all_clients = stop_all
        self.switching(run)

    def test_a_switch_while_the_connect_itself_runs(self):
        def run():
            self.cm._disconnect_client(uuid="saved")
            release = self.hold_connects()
            late = InBackground(self.cm.connect_client,
                                self.cm.credentials[0])
            self.assertTrue(self.srv.held.wait(5))
            self.cm.switch_user("p1")
            release.set()
            self.assertFalse(late.join())
            self.srv.hold.clear()
        self.switching(run)


class EveryLoginClearedWhileAConnectRunsTest(_Case):
    def test_it_is_not_registered(self):
        """`--clear` empties the list and leaves no note of which uuids went."""
        release = self.hold_connects()
        late = InBackground(self.cm.connect_client, self.cm.credentials[0])
        self.assertTrue(self.srv.held.wait(5))
        self.cm.remove_all_clients()
        release.set()
        self.assertFalse(late.join())
        self.assertEqual({}, self.cm.clients)


class AChangedLoginIsUsedTest(_Case):
    def setUp(self):
        super().setUp()
        self.announced = []
        self.cm.on_server_connected = lambda: self.announced.append(
            [s["address"] for s in PlayerGateway().rebuild_source().servers()])

    def test_an_address_saved_while_a_connect_runs(self):
        """The running one is on the old route, and would leave the next
        reconnect to find the new one."""
        for old, new in ((self.remote, self.home), (self.home, ""),
                         (self.remote, self.home)):
            self.cm._disconnect_client(uuid="saved")
            release = self.hold_connects()
            running = InBackground(self.cm.connect_client,
                                   self.cm.credentials[0])
            self.assertTrue(self.srv.held.wait(5))
            self.announced.clear()
            save = InBackground(self.cm.set_local_address, "saved", new)
            self.wait(lambda: self.cm.credentials[0].get(
                "local_address") == new, "never saved")
            release.set()
            self.assertTrue(running.join())
            self.assertTrue(save.join()[0])
            self.assertEqual(new or self.remote, self.route())
            self.assertEqual([[new or self.remote]], self.announced,
                             "the library was not given the new route")
            self.srv.hold.clear()

    def test_a_connect_that_outlasts_the_wait(self):
        release = self.hold_connects()
        running = InBackground(self.cm.connect_client, self.cm.credentials[0])
        self.assertTrue(self.srv.held.wait(5))
        with mock.patch.object(clients, "RECONNECT_WAIT_SECS", 0.2):
            self.assertEqual((True, LOCAL_ANSWERED),
                             self.cm.set_local_address("saved", self.home))
        release.set()
        self.assertTrue(running.join())
        self.assertEqual(self.home, self.saved()[0]["local_address"])
        self.assertTrue(self.connect_again())
        self.assertEqual(self.home, self.route())

    def test_an_address_saved_while_disconnected_connects(self):
        """The public address is down, which is when somebody types the home
        one."""
        self.cm.credentials[0]["address"] = NOBODY
        for _ in range(3):
            self.cm._disconnect_client(uuid="saved")
            self.assertEqual((True, LOCAL_ANSWERED),
                             self.cm.set_local_address("saved", self.home))
            self.assertEqual(self.home, self.route())
        self.assertEqual([[self.home]] * 3, self.announced)

    def test_offline_mode_saves_it_and_asks_nobody(self):
        with mock.patch.object(settings, "work_offline", True):
            for address in (self.home, "", self.home):
                self.assertEqual((True, None),
                                 self.cm.set_local_address("saved", address))
                self.assertEqual(address, self.saved()[0]["local_address"])
        self.assertEqual([], self.srv.seen)
        self.assertEqual({}, self.cm.clients)

    def test_a_sign_in_while_a_connect_runs(self):
        for _ in range(3):
            self.cm._disconnect_client(uuid="saved")
            release = self.hold_connects()
            running = InBackground(self.cm.connect_client,
                                   self.cm.credentials[0])
            self.assertTrue(self.srv.held.wait(5))
            old = self.cm.credentials[0]["AccessToken"]
            again = InBackground(self.cm.reauthenticate,
                                 "saved", "alice", "pw")
            self.wait(lambda: self.cm.credentials[0]["AccessToken"] != old,
                      "never saved")
            release.set()
            running.join()
            self.assertEqual(("saved", None), again.join())
            self.assertEqual(
                self.saved()[0]["AccessToken"],
                self.cm.clients["saved"].config.data["auth.token"])
            self.srv.hold.clear()

    def test_a_sign_in_connects_in_offline_mode_too(self):
        """It is asking for the server, and a new one always has."""
        with mock.patch.object(settings, "work_offline", True):
            self.cm.reauthenticate("saved", "alice", "pw")
        self.assertEqual(["saved"], list(self.cm.clients))

    def test_a_stale_login_connects_as_it_is_saved_now(self):
        """The verifier and a websocket's redial hold the dict from before."""
        stale = dict(self.cm.credentials[0])
        for _ in range(3):
            self.cm.reauthenticate("saved", "alice", "pw")
            self.cm._disconnect_client(uuid="saved")
            self.assertTrue(self.cm.connect_client(dict(stale)))


class WhatTheServerSaysAboutItselfTest(_Case):
    """Master handed the apiclient the saved login and got this for free."""

    def test_a_new_name_is_kept_and_nothing_else_is(self):
        self.cm.credentials[0]["local_address"] = self.home
        for name, version in (("Attic", "10.11.1"), ("Attic", "12.0.0"),
                              ("Cellar", "12.0.0")):
            self.srv.name, self.srv.version = name, version
            self.assertTrue(self.connect_again())
            saved = self.saved()[0]
            self.assertEqual(
                (name, version, self.remote, self.home, self.token),
                tuple(saved[k] for k in ("Name", "Version", "address",
                                         "local_address", "AccessToken")))
            self.assertIn("DateLastAccessed", saved)

    def test_a_connect_that_learns_nothing_writes_nothing(self):
        self.assertTrue(self.connect_again())
        with mock.patch.object(self.um, "save") as save:
            for _ in range(3):
                self.cm.credentials[0]["DateLastAccessed"] = "2001"
                self.assertTrue(self.connect_again())
                self.assertNotEqual(
                    "2001", self.cm.credentials[0]["DateLastAccessed"])
        save.assert_not_called()


class WhyItDidNotConnectTest(_Case):
    def test_any_of_the_routes_answering_means_signed_out(self):
        """At home, with a public address the router does not loop back:
        "did not answer" hid the one button that helps."""
        self.cm.credentials[0].update(address=NOBODY, AccessToken="dead",
                                      local_address=self.home)
        for _ in range(3):
            self.assertFalse(self.connect_again())
            self.assertEqual(CONNECT_SIGNED_OUT,
                             self.cm.connection_problem("saved"))
        self.cm.credentials[0]["local_address"] = ""
        self.assertFalse(self.connect_again())
        self.assertEqual(CONNECT_UNREACHABLE,
                         self.cm.connection_problem("saved"))


class TheFileCouldNotBeWrittenTest(_Case):
    def test_the_dialog_hears_about_it_and_the_next_save_has_it(self):
        with mock.patch.object(users.durable, "replace_file",
                               side_effect=OSError("disk full")):
            for _ in range(3):
                self.assertEqual((False, None), PlayerGateway(
                    ).set_local_address("saved", self.home))
        self.assertNotIn("local_address", self.saved()[0])
        self.assertIsNone(self.cm.sign_ins.begin(
            clients.Attempt("p0")).reason, "the slot was not freed")
        self.assertTrue(self.cm.save_credentials())
        self.assertEqual(self.home, self.saved()[0]["local_address"])


if __name__ == "__main__":
    unittest.main()
