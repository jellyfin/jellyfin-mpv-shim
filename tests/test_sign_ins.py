"""One sign-in at a time, and what a late one may still do.

The rules are docs/architecture.md section 7.2. Every case here talks to
`_fake_jellyfin.FakeJellyfin` over a socket through the real apiclient.
"""

if __name__ == "__main__":
    import os
    import sys

    sys.path.insert(0, os.path.dirname(
        os.path.dirname(os.path.abspath(__file__))))

import json
import socket
import threading
import time
import unittest

from jellyfin_mpv_shim.constants import LOCAL_ANSWERED, LOCAL_BUSY
from jellyfin_mpv_shim.sign_in import TIMED_OUT

from tests._fake_jellyfin import FakeJellyfin, InBackground, client_manager


class _Case(unittest.TestCase):
    """Profile "p0" is signed in to one server as alice; "p1" is empty."""

    def setUp(self):
        self.srv = self.server()
        self.home = self.srv.door()                 # a LAN literal
        self.remote = self.srv.door("localhost")    # a name: public
        self.token = self.srv.issue("alice", "dev-p0")
        self.cm, self.um = client_manager(self, {
            "p0": [self.login_for()], "p1": []})
        self.addCleanup(self.srv.close)

    def server(self, *a, **k):
        server = FakeJellyfin(*a, **k)
        self.addCleanup(server.close)
        return server

    def login_for(self, **kw):
        return dict({"uuid": "saved", "Id": "SRV", "UserId": "id-alice",
                     "username": "alice", "Name": "Home",
                     "address": self.remote, "AccessToken": self.token}, **kw)

    def saved(self, profile="p0"):
        """What is on disk, which is what the next launch gets."""
        with open(self.users_file, encoding="utf-8") as f:
            data = json.load(f)
        return next(u for u in data["users"]
                    if u["id"] == profile)["credentials"]

    def works(self, login):
        return login["AccessToken"] in self.srv.tokens

    def wait(self, fn, why):
        deadline = time.time() + 5
        while not fn():
            self.assertLess(time.time(), deadline, why)
            time.sleep(0.01)


class OneAtATimeTest(_Case):
    def test_a_second_sign_in_is_refused_until_the_first_is_over(self):
        for _ in range(3):
            first = self.cm.begin_sign_in()
            self.assertIsNone(self.cm.begin_sign_in())
            self.assertIsNone(self.cm.begin_sign_in(waiting=True))
            self.assertFalse(self.cm.login(self.remote, "bob", "pw"),
                             "the command line got round the slot")
            self.assertEqual((False, LOCAL_BUSY), self.cm.set_local_address(
                "saved", self.home))
            self.assertFalse(
                self.cm.login(self.remote, "alice", "typo", attempt=first))
        self.assertNotIn("local_address", self.saved()[0])

    def test_a_written_sign_in_is_past_cancelling(self):
        """The write is the point of no return; the connect after it is not
        part of the attempt, and the slot is free for it."""
        attempt = self.cm.begin_sign_in()
        during = []
        connect = self.cm.connect_client

        def connecting(server, do_retries=True):
            during.append((self.cm.sign_ins.pending(),
                           self.cm.sign_ins.cancel(attempt)))
            return connect(server, do_retries)
        self.cm.connect_client = connecting
        new = self.cm.login(self.home, "bob", "pw", attempt)
        self.assertEqual([(None, None)], during)
        self.assertEqual([new], [c["uuid"] for c in self.saved()])
        self.assertIsNone(attempt.reason)


class TheRequestHoldsTheSlotTest(_Case):
    """From the password going out to its answer. A server cancels the last
    token with each one it issues, so with two requests out nobody can tell
    which token is the good one."""

    def in_flight(self, how, user="alice"):
        release = self.srv.hold["before"] = threading.Event()
        self.srv.held.clear()
        first = self.cm.begin_sign_in(server=self.home, username=user)
        call = InBackground(self.cm.login, self.home, user, "pw", first)
        self.assertTrue(self.srv.held.wait(5))
        # Not a short limit: a slow machine would reach it before the
        # request is out.
        (self.cm.sign_ins.cancel if how == "cancelled"
         else self.cm.sign_ins._expire)(first)
        return call, release

    def test_the_next_one_starts_after_the_answer_and_works(self):
        for how in ("cancelled", "timed out"):
            for _ in range(3):
                with self.subTest(how=how):
                    call, release = self.in_flight(how)
                    self.assertIsNone(self.cm.sign_ins.pending(),
                                      "the form stays locked")
                    self.assertIsNone(self.cm.begin_sign_in())
                    self.assertIsNone(self.cm.begin_sign_in(waiting=True))
                    self.assertEqual(
                        (False, LOCAL_BUSY),
                        self.cm.set_local_address("saved", self.home))
                    told = []
                    self.cm.sign_ins.on_change = lambda: told.append(
                        self.cm.sign_ins.busy())
                    release.set()
                    self.assertFalse(call.join())
                    self.assertEqual([False], told[-1:],
                                     "the form is not told that it is free")
                    self.srv.hold.clear()
                    self.assertEqual(
                        "saved", self.cm.login(self.remote, "alice", "pw"))
                    self.assertEqual(1, len(self.saved()))
                    self.assertTrue(self.works(self.saved()[0]))
                    self.assertIn("saved", self.cm.clients)

    def test_one_that_failed_frees_it_too(self):
        call, release = self.in_flight("cancelled")

        def failing(*a, **k):
            raise OSError("gone")
        self.cm._finalize_login = failing
        release.set()
        with self.assertRaises(OSError):
            call.join()
        self.assertIsNotNone(self.cm.begin_sign_in())

    def test_given_up_before_it_is_sent_nothing_is_sent(self):
        """...and the slot is free at once: nothing was asked for yet."""
        self.srv.approved = "alice"
        for how in ("cancelled", "timed out"):
            for entrance, args in (
                    ("login", (self.home, "alice", "pw")),
                    ("reauthenticate", ("saved", "alice", "pw")),
                    ("login_with_quick_connect", (self.home,)),
                    ("reauthenticate_with_quick_connect", ("saved",))):
                with self.subTest(how=how, entrance=entrance):
                    quick = "quick" in entrance
                    attempt = self.cm.begin_sign_in(server=self.home,
                                                    waiting=quick)
                    make = self.cm._client_for

                    def giving_up(profile):
                        # The form goes while the address is being asked.
                        if how == "cancelled":
                            self.cm.sign_ins.cancel(attempt)
                        else:
                            self.cm.sign_ins._expire(attempt)
                        free = self.cm.begin_sign_in()
                        self.assertIsNotNone(free)
                        self.cm.sign_ins.finish(free)
                        return make(profile)
                    self.cm._client_for = giving_up
                    got = getattr(self.cm, entrance)(*args, attempt=attempt)
                    self.cm._client_for = make
                    self.assertFalse(got[0] if "re" == entrance[:2] else got)
                    self.assertEqual([self.token],
                                     [c["AccessToken"] for c in self.saved()])
                    self.assertIn(self.token, self.srv.tokens)
        self.assertEqual([], [p for _d, p, _t in self.srv.seen
                              if "/authenticate" in p])


class ALateAnswerTest(_Case):
    """The server cancels the saved token when it accepts a sign-in. Nobody
    is waiting for that one, so the saved login is given the new token."""

    def give_up(self, how, when="after", entrance="login", **kw):
        """Sign alice in from another address, held by the server, and give
        up on it. Returns the running call and the event that lets go."""
        release = self.srv.hold[when] = threading.Event()
        self.srv.held.clear()
        args = ((self.home, "alice", "pw") if entrance == "login"
                else ("saved", "alice", "pw"))
        attempt = self.cm.begin_sign_in(server=self.home, **kw)
        call = InBackground(getattr(self.cm, entrance), *args,
                            attempt=attempt)
        self.assertTrue(self.srv.held.wait(5))
        (self.cm.sign_ins.cancel if how == "cancelled"
         else self.cm.sign_ins._expire)(attempt)
        self.srv.hold.clear()
        return call, release

    def assert_untouched_but_working(self, before):
        after = self.saved()
        self.assertEqual(1, len(after), "the late sign-in added a login")
        self.assertTrue(self.works(after[0]), "the saved login is signed out")
        for key in ("uuid", "address", "Name", "username", "UserId"):
            self.assertEqual(before[0].get(key), after[0].get(key), key)
        self.assertFalse(after[0].get("local_address"))

    def test_the_saved_login_works_afterwards(self):
        for how in ("cancelled", "timed out"):
            for entrance in ("login", "reauthenticate"):
                for _ in range(2):
                    with self.subTest(how=how, entrance=entrance):
                        before = self.saved()
                        call, release = self.give_up(how, entrance=entrance)
                        self.assertFalse(self.works(before[0]),
                                         "the premise: the server cancelled "
                                         "the saved token")
                        release.set()
                        got = call.join()
                        self.assertFalse(got[0] if entrance != "login"
                                         else got)
                        self.assert_untouched_but_working(before)
                        self.assertEqual(
                            self.saved()[0]["AccessToken"],
                            self.cm.clients["saved"].config.data[
                                "auth.token"], "still on the dead token")

    def test_spare_tokens_go_with_the_old_one(self):
        self.cm.credentials[0]["_alt_tokens"] = ["older"]
        call, release = self.give_up("cancelled")
        release.set()
        call.join()
        self.assertNotIn("_alt_tokens", self.saved()[0])

    def test_a_quick_connect_cancelled_after_its_approval_too(self):
        """Before the approval no token has been issued, so being replaced
        costs the saved login nothing (AQuickConnectWaitingTest)."""
        self.srv.approved = "alice"
        release = self.srv.hold["after"] = threading.Event()
        attempt = self.cm.begin_sign_in(server=self.home, waiting=True)
        call = InBackground(self.cm.login_with_quick_connect, self.home,
                            attempt=attempt)
        self.assertTrue(self.srv.held.wait(5))
        before = self.saved()
        self.cm.sign_ins.cancel(attempt)
        self.assertIsNone(self.cm.begin_sign_in(), "its token is on the way")
        release.set()
        self.assertFalse(call.join())
        self.assert_untouched_but_working(before)

    def test_an_account_that_is_not_saved_is_not_added(self):
        release = self.srv.hold["after"] = threading.Event()
        attempt = self.cm.begin_sign_in()
        call = InBackground(self.cm.login, self.home, "bob", "pw", attempt)
        self.assertTrue(self.srv.held.wait(5))
        self.cm.sign_ins.cancel(attempt)
        release.set()
        self.assertFalse(call.join())
        self.assertEqual([self.token], [c["AccessToken"]
                                        for c in self.saved()])

    def test_a_signed_out_login_is_not_signed_in_by_it(self):
        """Its `UserId` went with its token, so whose it is is not known."""
        self.cm.credentials[0].update(UserId=None, AccessToken=None)
        self.cm.save_credentials()
        before = self.saved()
        call, release = self.give_up("cancelled", entrance="reauthenticate")
        release.set()
        self.assertFalse(call.join()[0])
        self.assertEqual(before, self.saved())

    def test_a_login_removed_meanwhile_stays_removed(self):
        call, release = self.give_up("cancelled")
        self.cm.remove_client("saved")
        release.set()
        call.join()
        self.assertEqual([], self.saved())

    def test_it_goes_to_the_profile_the_attempt_began_in(self):
        call, release = self.give_up("cancelled")
        self.cm.switch_user("p1")
        release.set()
        call.join()
        self.assertTrue(self.works(self.saved("p0")[0]))
        self.assertEqual([], self.saved("p1"))
        self.assertEqual({}, self.cm.clients)


class AQuickConnectWaitingTest(_Case):
    def waiting(self, **kw):
        attempt = self.cm.begin_sign_in(server=self.home, waiting=True, **kw)
        shown = threading.Event()
        call = InBackground(self.cm.login_with_quick_connect, self.home,
                            lambda code: shown.set(), attempt)
        self.assertTrue(shown.wait(5))
        return attempt, call

    def test_another_sign_in_replaces_it(self):
        """The old code, approved afterwards, saves nothing."""
        for _ in range(3):
            attempt, call = self.waiting()
            self.assertIsNone(self.cm.sign_ins.pending())
            self.assertEqual("saved",
                             self.cm.login(self.remote, "alice", "pw"))
            self.srv.approved = "bob"
            self.assertFalse(call.join())
            self.srv.approved = None
        self.assertEqual(["saved"], [c["uuid"] for c in self.saved()])

    def test_a_local_address_save_goes_through_and_it_lands_after(self):
        attempt, call = self.waiting()
        held, go = threading.Event(), threading.Event()
        probe = self.cm._probe_server_id

        def slow_probe(url):
            held.set()
            go.wait(5)
            return probe(url)
        self.cm._probe_server_id = slow_probe
        edit = InBackground(self.cm.set_local_address, "saved", self.home)
        self.assertTrue(held.wait(5))
        self.srv.approved = "bob"
        self.wait(lambda: attempt._timer, "the approval was not seen")
        time.sleep(0.1)
        self.assertEqual([("saved", "id-alice")], [
            (c["uuid"], c["UserId"]) for c in self.saved()],
            "it did not wait its turn")
        go.set()
        self.assertEqual((True, LOCAL_ANSWERED), edit.join())
        new = call.join()
        self.assertEqual([(new, "id-bob")], [
            (c["uuid"], c["UserId"]) for c in self.saved()])

    def test_its_turn_has_to_come_inside_its_own_limit(self):
        self.cm.sign_ins.limit = 0.3
        attempt, call = self.waiting()
        from jellyfin_mpv_shim.sign_in import ADDRESS, Attempt
        edit = Attempt("p0", kind=ADDRESS)
        self.cm.sign_ins.begin(edit)
        edit._timer.cancel()            # an edit that never ends
        self.srv.approved = "bob"
        self.assertFalse(call.join())
        self.assertEqual(TIMED_OUT, attempt.reason)

    def test_the_profile_is_the_one_it_began_in(self):
        for entrance in ("add", "again"):
            with self.subTest(entrance=entrance):
                self.srv.approved = None
                if entrance == "add":
                    _a, call = self.waiting()
                    user = "bob"
                else:
                    login = self.saved("p0")[0]
                    attempt = self.cm.begin_sign_in(waiting=True)
                    shown = threading.Event()
                    call = InBackground(
                        self.cm.reauthenticate_with_quick_connect,
                        login["uuid"], lambda code: shown.set(),
                        attempt=attempt)
                    self.assertTrue(shown.wait(5))
                    user = login["username"]
                self.cm.switch_user("p1")
                self.srv.approved = user
                got = call.join()
                self.assertTrue(got if entrance == "add" else got[0])
                self.assertEqual([], self.saved("p1"))
                # Another person replaces the login there, too.
                self.assertEqual(["id-" + user],
                                 [c["UserId"] for c in self.saved("p0")])
                self.assertEqual({}, self.cm.clients)
                self.cm.switch_user("p0")


class WhoseDeviceTest(_Case):
    """Both profiles are signed in as alice. A token is for an account on a
    device, so asking for one on the other profile's signs that one out."""

    def setUp(self):
        super().setUp()
        self.other = self.srv.issue("alice", "dev-p1")
        self.um.append_credentials_for("p1", self.login_for(
            uuid="other", AccessToken=self.other))

    def test_a_sign_in_that_outlives_a_switch(self):
        self.srv.approved = "alice"
        for entrance, args in (
                ("login", (self.remote, "alice", "pw")),
                ("reauthenticate", ("saved", "alice", "pw")),
                ("login_with_quick_connect", (self.remote,)),
                ("reauthenticate_with_quick_connect", ("saved",))):
            for _ in range(2):
                with self.subTest(entrance=entrance):
                    attempt = self.cm.begin_sign_in(
                        server=self.remote, waiting="quick" in entrance)
                    before = self.saved("p0")[0]["AccessToken"]
                    self.cm.switch_user("p1")
                    got = getattr(self.cm, entrance)(*args, attempt=attempt)
                    self.assertEqual("saved", got[0] if "re" == entrance[:2]
                                     else got)
                    mine, = self.saved("p0")
                    self.assertNotEqual(before, mine["AccessToken"])
                    self.assertEqual(
                        ("id-alice", "dev-p0"),
                        self.srv.tokens.get(mine["AccessToken"]))
                    self.assertEqual(self.other,
                                     self.saved("p1")[0]["AccessToken"])
                    self.assertIn(self.other, self.srv.tokens)
                    self.cm.switch_user("p0")

    def test_downloading_for_the_other_profile(self):
        """`credential_client`, with one way in and with several."""
        for spares in ([], ["spent"]):
            with self.subTest(spares=spares):
                with self.cm._switch_lock:
                    login = self.um.credentials_of("p1")[0]
                    login["_alt_tokens"] = spares
                    self.um.append_credentials_for("p1", login)
                # p0 has the same account, and is asked first.
                self.um.get("p0")["credentials"] = []
                uuid, client = self.cm.credential_client("SRV", "id-alice")
                self.addCleanup(client.stop)
                self.assertEqual("other", uuid)
                self.assertEqual("dev-p1",
                                 client.config.data["app.device_id"])


class WhoseLoginTest(_Case):
    def test_a_re_auth_that_outlives_a_switch_lands_in_the_first_profile(
            self):
        """The switch falls where the routes are looked up, before anything
        has been sent: the profile used to be read after that."""
        self.cm.credentials[0]["local_address"] = self.home
        self.cm.save_credentials()
        probe = self.cm._probe_server_id
        for _ in range(3):
            def switching(url):
                self.cm._probe_server_id = probe
                self.cm.switch_user("p1")
                return probe(url)
            self.cm._probe_server_id = switching
            self.assertEqual(("saved", None),
                             self.cm.reauthenticate("saved", "alice", "pw"))
            self.assertEqual([], self.saved("p1"))
            self.assertTrue(self.works(self.saved("p0")[0]))
            self.cm.switch_user("p0")

    def test_a_re_auth_begun_during_a_switch_is_for_the_old_profile(self):
        """The form passes the profile that was on screen, and by the time
        this runs another one is active."""
        for _ in range(3):
            self.cm.switch_user("p1")
            attempt = self.cm.begin_sign_in(owner_id="p0")
            self.assertEqual(("saved", None), self.cm.reauthenticate(
                "saved", "alice", "pw", attempt=attempt))
            self.assertTrue(self.works(self.saved("p0")[0]))
            self.assertEqual([], self.saved("p1"))

    def test_another_person_replaces_the_login(self):
        """Owner, 2026-12-19: one login per server on a profile. Another
        person signing in replaces it, under a fresh uuid, so nothing keyed
        by the old one is taken for theirs."""
        self.assertTrue(self.cm.connect_client(self.cm.credentials[0]))
        last = "saved"
        for who in ("bob", "alice", "bob"):
            with self.subTest(who=who):
                with self.assertLogs("clients", "INFO") as logged:
                    new, reason = self.cm.reauthenticate(last, who, "pw")
                self.assertIsNone(reason)
                self.assertNotEqual(last, new)
                self.assertIn(last, " ".join(logged.output),
                              "the log names the login it removed")
                self.assertEqual([(new, "id-" + who)], [
                    (c["uuid"], c["UserId"]) for c in self.saved()])
                self.assertEqual([new], [
                    c["uuid"] for c in self.cm.credentials])
                self.wait(lambda: list(self.cm.clients) == [new],
                          "only the new login is connected")
                self.assertTrue(self.works(self.saved()[0]))
                last = new
        # The same account again refreshes it in place.
        self.assertEqual((last, None),
                         self.cm.reauthenticate(last, "bob", "pw"))
        self.assertEqual([last], [c["uuid"] for c in self.saved()])

    def test_adding_the_server_as_another_person_replaces_it_too(self):
        last = "saved"
        for who in ("bob", "alice", "bob"):
            with self.subTest(who=who):
                new = self.cm.login(self.remote, who, "pw")
                self.assertTrue(new)
                self.assertNotEqual(last, new)
                self.assertEqual([(new, "id-" + who)], [
                    (c["uuid"], c["UserId"]) for c in self.saved()])
                last = new

    def test_a_login_that_lost_its_user_id_is_not_another_person(self):
        """The apiclient blanks `UserId` with a refused token, and v3.3.0
        could save that."""
        self.cm.credentials[0].update(UserId=None, AccessToken=None)
        self.cm.save_credentials()
        self.assertEqual(("saved", None),
                         self.cm.reauthenticate("saved", "alice", "pw"))
        self.assertEqual([("saved", "id-alice")], [
            (c["uuid"], c["UserId"]) for c in self.saved()])

    def test_adding_a_second_address_says_which_login_it_went_to(self):
        self.assertEqual("saved", self.cm.login(self.home, "alice", "pw"))
        self.assertEqual([(self.remote, self.home)], [
            (c["address"], c["local_address"]) for c in self.saved()])


class ALoginLeftBy330IsSetAsideTest(_Case):
    """v3.3.0 could save two people's logins for one server on a profile.
    Owner, 2026-12-20: the stopgap is dormancy, least impact for a rare
    case -- the newest login stays; the other is inert except to delete and
    a later re-home; signing in as that person swaps the two."""

    def setUp(self):
        self.srv = self.server(users=("alice", "bob", "carol"))
        self.home = self.srv.door()
        self.remote = self.srv.door("localhost")
        self.token = self.srv.issue("alice", "dev-p0")
        bob_token = self.srv.issue("bob", "dev-p0")
        alice = self.login_for()
        bob = self.login_for(uuid="bob-login", UserId="id-bob",
                             username="bob", AccessToken=bob_token)
        self.cm, self.um = client_manager(self, {
            "p0": [alice, bob], "p1": [dict(alice, uuid="p1-alice")]})

    def dormant(self, profile="p0"):
        with open(self.users_file, encoding="utf-8") as f:
            data = json.load(f)
        return [c["uuid"] for c in next(
            u for u in data["users"] if u["id"] == profile).get("dormant", [])]

    def uuids(self, profile="p0"):
        return [c["uuid"] for c in self.saved(profile)]

    def test_the_newest_stays_and_the_other_is_set_aside(self):
        for _ in range(3):
            self.assertEqual(["bob-login"], self.uuids())
            self.assertEqual(["saved"], self.dormant())
            self.assertEqual(["bob-login"],
                             [c["uuid"] for c in self.cm.credentials])
            self.assertEqual(["p1-alice"], self.uuids("p1"),
                             "another profile was touched")
            self.assertEqual([], self.dormant("p1"))
            self.um.load()

    def test_a_re_auth_of_the_active_login_leaves_it_be(self):
        for _ in range(3):
            self.assertEqual(("bob-login", None),
                             self.cm.reauthenticate("bob-login", "bob", "pw"))
            self.assertEqual(["bob-login"], self.uuids())
            self.assertEqual(["saved"], self.dormant())

    def test_signing_in_as_the_set_aside_person_swaps(self):
        """Back and forth, keeping each uuid, so nothing written under
        either login is taken for a new one; nothing is deleted."""
        for _ in range(3):
            self.assertEqual("saved", self.cm.login(self.remote, "alice", "pw"))
            self.assertEqual(["saved"], self.uuids())
            self.assertEqual(["bob-login"], self.dormant())
            self.assertEqual("bob-login",
                             self.cm.login(self.remote, "bob", "pw"))
            self.assertEqual(["bob-login"], self.uuids())
            self.assertEqual(["saved"], self.dormant())

    def test_every_write_of_a_swap_is_whole(self):
        """A swap that reaches the disk in two writes loses a login, or
        saves it twice, to a crash in between. Both entrances: a sign-in
        on the active profile, and one that outlived a switch."""
        writes, real = [], self.um._write_durably

        def record(path, payload):
            if path == self.users_file:
                writes.append(json.loads(json.dumps(payload)))
            return real(path, payload)

        self.um._write_durably = record
        for handed_off in (False, True, False, True):
            with self.subTest(handed_off=handed_off):
                del writes[:]
                who = "alice" if self.uuids() == ["bob-login"] else "bob"
                attempt = self.cm.begin_sign_in(server=self.remote)
                if handed_off:
                    self.cm.switch_user("p1")
                self.assertTrue(self.cm.login(self.remote, who, "pw",
                                              attempt=attempt))
                if handed_off:
                    self.cm.switch_user("p0")
                self.assertTrue(writes)
                for data in writes:
                    p0 = next(u for u in data["users"] if u["id"] == "p0")
                    self.assertEqual(
                        ["bob-login", "saved"],
                        sorted(c["uuid"] for c in
                               p0["credentials"] + p0.get("dormant", [])),
                        "a write had a login missing or in both lists")

    def test_the_newest_is_the_last_used_after_a_twin_merge(self):
        """Alice at home, Bob, then Alice remote: the merge folds Alice into
        her first place, ahead of Bob, and she was the one used last. Last
        used is `DateLastAccessed`, the rule the twin merge picks by too;
        without one on every login, the list order."""
        old, new = "2026-11-01T10:00:00Z", "2026-12-01T10:00:00Z"
        for dates, kept, aside in (((new, old, new), "a-home", "bob-login"),
                                   ((old, new, old), "bob-login", "a-home"),
                                   ((None, None, None), "bob-login",
                                    "a-home")):
            with self.subTest(dates=dates):
                stamp = [{"DateLastAccessed": d} if d else {} for d in dates]
                cm, um = client_manager(self, {"p0": [
                    self.login_for(uuid="a-home", address=self.home,
                                   **stamp[0]),
                    self.login_for(uuid="bob-login", UserId="id-bob",
                                   username="bob", **stamp[1]),
                    self.login_for(uuid="a-remote", **stamp[2])]})
                for _ in range(3):
                    self.assertEqual([kept], self.uuids())
                    self.assertEqual([aside], self.dormant())
                    um.load()

    def test_clear_removes_the_set_aside_login_too(self):
        """`clear` removes every saved login (README), and a set-aside one
        holds a live token."""
        self.cm.remove_all_clients()
        self.assertEqual(([], []), (self.uuids(), self.dormant()))
        self.assertEqual(["p1-alice"], self.uuids("p1"))
        self.um.load()
        self.assertEqual([], self.dormant())

    def test_remove_server_deletes_its_set_aside_login(self):
        """Owner, 2026-12-20: a set-aside login is deleted with its server
        (it holds a live token). Only that server's, only this profile's."""
        self.um.set_active_credentials(
            [c for c in self.saved()], waking=(None, [self.login_for(
                uuid="other-aside", Id="OTHER", UserId="id-x")]))
        self.cm.remove_client("bob-login")
        self.assertEqual(([], ["other-aside"]), (self.uuids(), self.dormant()))
        self.assertEqual(["p1-alice"], self.uuids("p1"))

    def test_a_third_person_replaces_only_the_active_login(self):
        new = self.cm.login(self.remote, "carol", "pw")
        self.assertTrue(new)
        self.assertEqual([new], self.uuids())
        self.assertEqual(["saved"], self.dormant())


class TheAddressDialledTest(_Case):
    """Signed in over the home address, the other one is still the address.
    The apiclient reports where it ended up, not what was dialled."""

    def test_over_a_redirect(self):
        hop = self.srv.door(moves_to="/jellyfin")
        for entrance in ("again", "add"):
            for _ in range(2):
                with self.subTest(entrance=entrance):
                    self.cm.credentials[0]["local_address"] = hop
                    self.cm.save_credentials()
                    if entrance == "again":
                        got = self.cm.reauthenticate(
                            "saved", "alice", "pw", address=hop)[0]
                    else:
                        got = self.cm.login(hop, "alice", "pw")
                    self.assertEqual("saved", got)
                    self.assertEqual([(self.remote, hop)], [
                        (c["address"], c["local_address"])
                        for c in self.saved()])

    def test_over_a_port_the_apiclient_drops(self):
        """Nothing can listen on :80 here, so on the rule itself."""
        from jellyfin_mpv_shim.clients import ClientManager, same_address
        self.assertTrue(same_address("http://10.0.0.5:80", "http://10.0.0.5"))
        self.assertFalse(same_address("http://10.0.0.5:80",
                                      "https://10.0.0.5"))
        for saved_as in ("http://10.0.0.5", "http://10.0.0.5:80"):
            prior = self.login_for(local_address=saved_as)
            server = {"address": "http://10.0.0.5"}
            ClientManager._carry_routes(server, "http://10.0.0.5:80", prior,
                                        prior, None)
            self.assertEqual((self.remote, saved_as),
                             (server["address"], server["local_address"]))

    def test_a_saved_address_is_dialled_as_it_is_saved(self):
        """Without its :80, adding the port a typed one gets would dial
        another server."""
        saved = self.login_for(address="http://10.0.0.5")
        self.assertEqual("http://10.0.0.5", self.cm._reauth_address(
            saved, "http://10.0.0.5"))
        self.assertEqual("http://10.0.0.6:8096", self.cm._reauth_address(
            saved, "http://10.0.0.6"))

    def test_another_person_signing_in_at_home_gets_both_addresses(self):
        self.cm.credentials[0]["local_address"] = self.home
        self.cm.save_credentials()
        new, _r = self.cm.reauthenticate("saved", "bob", "pw")
        self.assertIn(("/users/authenticatebyname"), [
            p for door, p, _t in self.srv.seen if str(door) in self.home],
            "the premise: it went over the home address")
        self.assertEqual([(new, self.remote, self.home)], [
            (c["uuid"], c["address"], c["local_address"])
            for c in self.saved()])


class TheServersOwnLocalAddressTest(_Case):
    """At sign-in the server's LocalAddress is saved as the home address
    only when it answers as this server, asked over HTTP: a container
    reports the address inside it, which answers nothing here."""

    def sign_in_reporting(self, local):
        other = self.server("SRV2", "Other")
        other.local_address = local(other)
        remote = other.door("localhost")
        self.assertTrue(self.cm.login(remote, "alice", "pw"))
        return next(c for c in self.saved() if c.get("Id") == "SRV2")

    def test_one_that_answers_as_this_server_is_saved(self):
        home = []
        login = self.sign_in_reporting(
            lambda srv: home.append(srv.door()) or home[0])
        self.assertEqual(home[0], login.get("local_address"))

    def test_one_that_answers_nothing_is_not(self):
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            dead = "http://127.0.0.1:%d" % s.getsockname()[1]
        login = self.sign_in_reporting(lambda srv: dead)
        self.assertFalse(login.get("local_address"))

    def test_one_that_answers_as_another_server_is_not(self):
        login = self.sign_in_reporting(lambda srv: self.home)
        self.assertFalse(login.get("local_address"))


class TryAnywayKeepsTheTokenThatWorkedTest(_Case):
    """A merged login's spare token that signs in through "Try Anyway" is
    the one saved, not the dead one the next launch would present first."""

    def test_the_spare_that_worked_is_saved(self):
        live = self.token
        self.cm.credentials[0].update(AccessToken="stale",
                                      _alt_tokens=[live])
        self.cm.save_credentials()
        self.srv.id = "NEW"
        self.assertFalse(self.cm.connect_client(self.cm.credentials[0]))
        self.assertTrue(self.cm.connect_client(self.cm.credentials[0],
                                               server_id="NEW"))
        on_disk = self.saved()[0]
        self.assertEqual((live, "NEW"), (on_disk["AccessToken"],
                                         on_disk["Id"]))
        self.assertNotIn("_alt_tokens", on_disk)
        self.assertEqual(live, self.cm.credentials[0]["AccessToken"])
        self.assertNotIn("_alt_tokens", self.cm.credentials[0])


class TheHelperTest(unittest.TestCase):
    def test_an_error_on_the_thread_is_not_a_false_answer(self):
        with self.assertRaises(ZeroDivisionError):
            InBackground(lambda: 1 / 0).join()


class AClearedHomeAddressTest(_Case):
    def test_signing_in_again_does_not_fill_it_in(self):
        self.cm._local_address_offer = lambda client, server: self.home
        self.cm.reauthenticate("saved", "alice", "pw")
        self.assertEqual(self.home, self.saved()[0]["local_address"],
                         "the premise: never set, so it is offered")
        self.cm.set_local_address("saved", "")
        for _ in range(3):
            self.cm.reauthenticate("saved", "alice", "pw")
            self.assertEqual("", self.saved()[0]["local_address"])


if __name__ == "__main__":
    unittest.main()
