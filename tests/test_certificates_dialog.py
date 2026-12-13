"""The Certificates dialog and where it is reached from.

Driven through the real browser and layout (tests/_shell_harness.py), with
a controller that stands in for the gateway's certificate methods.
"""

if __name__ == "__main__":
    import os
    import sys

    sys.path.insert(0, os.path.dirname(
        os.path.dirname(os.path.abspath(__file__))))

import os
import sys
import unittest

sys.argv = [sys.argv[0]]      # importing the shim reaches args.get_args()

from jellyfin_mpv_shim.mpvtk_browser.app import MpvtkBrowser  # noqa: E402
from tests._shell_harness import (  # noqa: E402
    FakeController, FakeSource, _SyncPool, build_scene, ids)

SERVER = "https://jf.example.com:8920"


class CertController(FakeController):
    def __init__(self):
        super().__init__()
        self.installed = []
        self.removed = []
        #: Answers to install_certificates, one per call; the last repeats.
        self.results = [{"ok": True, "message": None,
                         "needs_password": False}]
        self.summary = {"https": True, "ca": [], "client": None}
        self.problem = None
        self.can_pick = True
        self.picked = None
        self.pick_calls = []
        #: Answers to open_certificate_file, one per call; the last repeats.
        self.open_results = [{"ok": True}]
        self.opened = []

    @property
    def result(self):
        return self.results[0]

    @result.setter
    def result(self, value):
        self.results = [value]

    def normalize_server_address(self, address):
        address = (address or "").strip()
        if address and "://" not in address:
            address = "http://" + address
        return address

    def certificate_summary(self, address):
        return dict(self.summary, https=address.startswith("https://"))

    def install_certificates(self, address, **kw):
        self.installed.append(dict(kw, address=address))
        result = self.results[0]
        if len(self.results) > 1:
            self.results.pop(0)
        return dict(result)

    def remove_certificates(self, address, ca=False, client=False):
        self.removed.append((address, ca, client))
        self.summary = {"https": True, "ca": [], "client": None}
        return True

    def tls_problem(self, address):
        return self.problem

    def can_pick_files(self):
        return self.can_pick

    def pick_certificate_file(self, title, initial_dir=None):
        self.pick_calls.append((title, initial_dir))
        return self.picked

    def open_certificate_file(self, which, path, password=None,
                              address=None):
        self.opened.append((which, path, password))
        result = self.open_results[0]
        if len(self.open_results) > 1:
            self.open_results.pop(0)
        return dict(result)


def browser():
    b = MpvtkBrowser(app=None, source=FakeSource(), controller=CertController())
    b._pool = _SyncPool()
    b.server = "srv1"
    return b


def texts(nodes):
    return " ".join(str(n.get("text") or "") for n in nodes)


def box(nodes, fid):
    return next(n for n in nodes if n.get("id") == fid)


class DialogTest(unittest.TestCase):
    def setUp(self):
        self.b = browser()
        self.c = self.b.controller
        self.saved = []

    def open(self, address=SERVER):
        self.b.open_certificates(address, name="Home",
                                 on_saved=lambda: self.saved.append(1))
        return build_scene(self.b)

    def test_it_shows_the_fields_for_an_https_server(self):
        nodes, _h = self.open()
        found = ids(nodes)
        for fid in ("certs-ca", "certs-client", "certs-ca-browse",
                    "certs-client-browse", "certs-save", "certs-close"):
            self.assertIn(fid, found)
        # The key comes in the client certificate's file, no field of its own.
        self.assertNotIn("certs-key", found)
        self.assertNotIn("certs-key-browse", found)
        # No password until a file needs one.
        self.assertNotIn("certs-pass", found)

    def test_without_a_file_window_there_is_no_browse(self):
        self.c.can_pick = False
        nodes, _h = self.open()
        self.assertIn("certs-ca", ids(nodes))
        self.assertNotIn("certs-ca-browse", ids(nodes))

    def test_plain_http_only_explains(self):
        nodes, _h = self.open("http://jf.example.com:8096")
        found = ids(nodes)
        self.assertIn("certs-close", found)
        self.assertNotIn("certs-ca", found)

    def test_no_address_is_a_message_not_a_dialog(self):
        self.b.open_certificates("  ")
        found = ids(build_scene(self.b)[0])
        self.assertNotIn("certs-ca", found)
        self.assertIn("dlg-ok", found)

    def test_save_installs_closes_and_reports(self):
        _n, h = self.open()
        h["certs-ca"]["change"]('"C:\\certs\\ca.pem"')
        h["certs-client"]["change"]("me.p12")
        h["certs-save"]["click"]()
        call = self.c.installed[0]
        self.assertEqual((call["address"], call["ca_path"],
                          call["client_path"], call["client_password"]),
                         (SERVER, '"C:\\certs\\ca.pem"', "me.p12", None))
        self.assertIsNone(self.b._dialog)
        self.assertEqual(self.saved, [1])

    def test_save_with_nothing_new_just_closes(self):
        _n, h = self.open()
        h["certs-save"]["click"]()
        self.assertEqual(self.c.installed, [])
        self.assertIsNone(self.b._dialog)
        self.assertEqual(self.saved, [])        # no reconnect either

    def test_spaces_only_count_as_nothing(self):
        _n, h = self.open()
        h["certs-client"]["change"]("   ")
        h["certs-save"]["click"]()
        self.assertEqual(self.c.installed, [])
        self.assertIsNone(self.b._dialog)

    def test_a_failure_keeps_the_dialog_open(self):
        self.c.result = {"ok": False, "message": "The server rejected it."}
        _n, h = self.open()
        h["certs-client"]["change"]("me.p12")
        h["certs-save"]["click"]()
        nodes, _h = build_scene(self.b)
        self.assertIn("The server rejected it.", texts(nodes))
        self.assertIn("certs-client", ids(nodes))
        self.assertEqual(self.saved, [])

    def test_installed_certificates_can_be_removed(self):
        self.c.summary = {
            "https": True,
            "ca": [{"subject": "CN=Home CA", "not_after": "2030-01-01T00"}],
            "client": {"subject": "CN=me,O=Home",
                       "not_after": "2027-05-01T00"}}
        _n, h = self.open()
        self.assertIn("certs-rm-ca", h)
        h["certs-rm-client"]["click"]()
        self.assertEqual(self.c.removed, [(SERVER, False, True)])
        self.assertEqual(self.saved, [1])
        _n, h = build_scene(self.b)
        self.assertNotIn("certs-rm-client", h)


class _Steps(unittest.TestCase):
    setUp = DialogTest.setUp
    open = DialogTest.open


class PasswordStepTest(_Steps):
    """A password is asked for when a file needs one, by the file's name."""

    def setUp(self):
        super().setUp()
        self.c.results = [
            {"ok": False, "needs_password": True, "password_for": "client",
             "file_name": "me.p12", "wrong_password": False},
            {"ok": False, "needs_password": True, "password_for": "client",
             "file_name": "me.p12", "wrong_password": True},
            {"ok": True}]

    def start(self):
        _n, h = self.open()
        h["certs-client"]["change"]("me.p12")
        h["certs-save"]["click"]()
        return build_scene(self.b)

    def test_it_asks_for_the_files_password(self):
        nodes, _h = self.start()
        self.assertIn("certs-pass", ids(nodes))
        self.assertIn("Enter the password for me.p12", texts(nodes))
        self.assertNotIn("certs-client", ids(nodes))

    def test_a_wrong_one_asks_again_and_a_right_one_saves(self):
        _n, h = self.start()
        h["certs-pass"]["change"]("nope")
        h["certs-pass-ok"]["click"]()
        self.assertEqual(self.c.installed[-1]["client_password"], "nope")
        nodes, h = build_scene(self.b)
        self.assertIn("Wrong password for me.p12", texts(nodes))
        self.assertEqual(box(nodes, "certs-pass").get("text"), "")
        # Forced, so the renderer drops what it still shows ("nope")...
        self.assertTrue(box(nodes, "certs-pass").get("force"))
        # ...once: after that the box is the user's to type in.
        nodes, h = build_scene(self.b)
        self.assertFalse(box(nodes, "certs-pass").get("force"))
        h["certs-pass"]["change"]("right")
        h["certs-pass"]["submit"]("right")
        self.assertEqual(self.c.installed[-1]["client_password"], "right")
        self.assertIsNone(self.b._dialog)
        self.assertEqual(self.saved, [1])

    def test_cancel_goes_back_to_the_files(self):
        _n, h = self.start()
        h["certs-pass-cancel"]["click"]()
        nodes, _h = build_scene(self.b)
        self.assertIn("certs-client", ids(nodes))
        self.assertEqual(box(nodes, "certs-client").get("text"), "me.p12")
        self.assertEqual(len(self.c.installed), 1)


class OneFileStepTest(_Steps):
    """One file with both a CA and a client certificate: the other half is
    asked about, and the answer goes back to install."""

    def ask(self, question, subjects=("Home CA",)):
        self.c.results = [{"ok": False, "question": question,
                           "file_name": "me.p12",
                           "subjects": list(subjects)}, {"ok": True}]
        _n, h = self.open()
        # The CA question is about a client file, the client one about a
        # CA file.
        field = ("certs-client" if question == "trust_contained_ca"
                 else "certs-ca")
        h[field]["change"]("me.p12")
        h["certs-save"]["click"]()
        return build_scene(self.b)

    def test_trusting_the_ca_in_a_client_file(self):
        nodes, h = self.ask("trust_contained_ca")
        self.assertIn("also contains the CA certificate Home CA",
                      texts(nodes))
        h["certs-q-yes"]["click"]()
        self.assertIs(self.c.installed[-1]["trust_contained_ca"], True)
        self.assertIsNone(self.b._dialog)

    def test_not_trusting_it(self):
        _n, h = self.ask("trust_contained_ca")
        h["certs-q-no"]["click"]()
        self.assertIs(self.c.installed[-1]["trust_contained_ca"], False)

    def test_using_the_client_certificate_in_a_ca_file(self):
        nodes, h = self.ask("use_contained_client", ["me"])
        self.assertIn("also contains the client certificate me",
                      texts(nodes))
        h["certs-q-yes"]["click"]()
        self.assertIs(self.c.installed[-1]["use_contained_client"], True)
        # Yes at Save fills the other field with the same file too.
        self.assertEqual(self.c.installed[-1]["client_path"], "me.p12")

    def test_a_new_file_forgets_the_answer(self):
        self.c.results = [
            {"ok": False, "question": "trust_contained_ca",
             "file_name": "me.p12", "subjects": ["Home CA"]},
            {"ok": False, "message": "Nope."}]
        _n, h = self.open()
        h["certs-client"]["change"]("me.p12")
        h["certs-save"]["click"]()
        _n, h = build_scene(self.b)
        h["certs-q-yes"]["click"]()           # answered, then failed
        self.assertIs(self.c.installed[-1]["trust_contained_ca"], True)
        _n, h = build_scene(self.b)
        h["certs-client"]["change"]("other.p12")
        h["certs-save"]["click"]()
        self.assertIsNone(self.c.installed[-1]["trust_contained_ca"])

    def test_after_a_no_that_failed_save_asks_again(self):
        self.c.results = [
            {"ok": False, "question": "trust_contained_ca",
             "file_name": "me.p12", "subjects": ["Home CA"]},
            {"ok": False, "message": "The server's certificate is not "
                                     "trusted."},
            {"ok": False, "question": "trust_contained_ca",
             "file_name": "me.p12", "subjects": ["Home CA"]},
            {"ok": True}]
        _n, h = self.open()
        h["certs-client"]["change"]("me.p12")
        h["certs-save"]["click"]()
        _n, h = build_scene(self.b)
        h["certs-q-no"]["click"]()
        nodes, h = build_scene(self.b)
        self.assertIn("The server's certificate is not trusted.",
                      texts(nodes))
        self.assertIn("certs-client", ids(nodes))
        h["certs-save"]["click"]()            # the same file, again
        self.assertIsNone(self.c.installed[-1]["trust_contained_ca"])
        _n, h = build_scene(self.b)
        h["certs-q-yes"]["click"]()
        self.assertIs(self.c.installed[-1]["trust_contained_ca"], True)
        self.assertIsNone(self.b._dialog)


class BrowseTest(_Steps):
    def test_a_picked_file_fills_the_field_and_is_saved(self):
        self.c.picked = "C:\\certs\\me.p12"
        _n, h = self.open()
        h["certs-client-browse"]["click"]()
        nodes, h = build_scene(self.b)
        self.assertEqual(box(nodes, "certs-client").get("text"),
                         "C:\\certs\\me.p12")
        h["certs-save"]["click"]()
        self.assertEqual(self.c.installed[-1]["client_path"],
                         "C:\\certs\\me.p12")

    def test_the_next_window_starts_in_the_same_folder(self):
        self.c.picked = os.path.join("certs", "me.p12")
        _n, h = self.open()
        h["certs-client-browse"]["click"]()
        _n, h = build_scene(self.b)
        h["certs-ca-browse"]["click"]()
        self.assertEqual(self.c.pick_calls[-1][1], "certs")

    def test_cancelled_window_changes_nothing(self):
        self.c.picked = None
        _n, h = self.open()
        h["certs-client"]["change"]("typed.p12")
        h["certs-client-browse"]["click"]()
        nodes, _h = build_scene(self.b)
        self.assertEqual(box(nodes, "certs-client").get("text"), "typed.p12")


class PasswordOnPickTest(_Steps):
    """A file chosen with Browse is read at once, so its password is asked
    for then, and not at Save."""

    P12 = os.path.join("certs", "me.p12")

    def setUp(self):
        super().setUp()
        self.c.picked = self.P12
        need = {"ok": False, "needs_password": True, "file_name": "me.p12",
                "password_for": "client", "wrong_password": False}
        self.c.open_results = [need, dict(need, wrong_password=True),
                               {"ok": True, "file_name": "me.p12"}]

    def pick(self):
        _n, h = self.open()
        h["certs-client-browse"]["click"]()
        return build_scene(self.b)

    def test_the_password_is_asked_for_right_after_the_pick(self):
        nodes, _h = self.pick()
        self.assertEqual(self.c.opened, [("client", self.P12, None)])
        self.assertIn("certs-pass", ids(nodes))
        self.assertIn("Enter the password for me.p12", texts(nodes))
        self.assertEqual(self.c.installed, [])      # no Save yet

    def test_a_wrong_one_asks_again_and_the_right_one_is_kept_for_save(self):
        _n, h = self.pick()
        h["certs-pass"]["change"]("nope")
        h["certs-pass-ok"]["click"]()
        self.assertEqual(self.c.opened[-1], ("client", self.P12, "nope"))
        nodes, h = build_scene(self.b)
        self.assertIn("Wrong password for me.p12", texts(nodes))
        self.assertTrue(box(nodes, "certs-pass").get("force"))
        self.assertEqual(box(nodes, "certs-pass").get("text"), "")
        h["certs-pass"]["submit"]("right")
        self.assertEqual(self.c.opened[-1], ("client", self.P12, "right"))
        # Back on the files, the field filled, nothing saved yet.
        nodes, h = build_scene(self.b)
        self.assertNotIn("certs-pass", ids(nodes))
        self.assertEqual(box(nodes, "certs-client").get("text"), self.P12)
        self.assertEqual(self.c.installed, [])
        # Save goes with that password, and so does not ask again.
        h["certs-save"]["click"]()
        self.assertEqual(self.c.installed[-1]["client_password"], "right")
        self.assertIsNone(self.b._dialog)

    def test_a_file_that_cannot_be_used_says_so_at_once(self):
        self.c.open_results = [{"ok": False, "message": "The file must hold "
                                "both a certificate and its private key."}]
        nodes, _h = self.pick()
        self.assertIn("must hold both a certificate", texts(nodes))
        self.assertIn("certs-client", ids(nodes))
        self.assertNotIn("certs-pass", ids(nodes))

    def test_cancel_keeps_the_file_and_save_asks_then(self):
        _n, h = self.pick()
        h["certs-pass-cancel"]["click"]()
        nodes, h = build_scene(self.b)
        self.assertEqual(box(nodes, "certs-client").get("text"), self.P12)
        h["certs-save"]["click"]()
        self.assertIsNone(self.c.installed[-1]["client_password"])

    def test_a_file_without_a_password_goes_straight_back(self):
        self.c.open_results = [{"ok": True, "file_name": "me.p12"}]
        nodes, _h = self.pick()
        self.assertNotIn("certs-pass", ids(nodes))
        self.assertEqual(box(nodes, "certs-client").get("text"), self.P12)

    def test_moving_on_while_the_file_is_read_does_not_leave_it_busy(self):
        # docs/browser-shell.md section 2: a guard is cleared in `always`,
        # because past the epoch `on_done` is dropped.
        from tests._shell_harness import _DeferredPool
        self.c.open_results = [{"ok": True, "file_name": "me.p12"}]
        self.b._pool = pool = _DeferredPool()
        _n, h = self.open()
        h["certs-client-browse"]["click"]()
        pool.release()                  # the window answers: reading starts
        self.assertEqual(len(pool.queued), 1)
        nodes, _h = build_scene(self.b)
        self.assertTrue(box(nodes, "certs-save").get("dis"))
        self.b._bump_epoch()
        pool.drain()                    # the read lands after the move
        nodes, _h = build_scene(self.b)
        self.assertFalse(box(nodes, "certs-save").get("dis"))
        self.assertFalse(box(nodes, "certs-client-browse").get("dis"))


class QuestionOnPickTest(_Steps):
    """A picked file that holds the other half too: asked about right after
    the pick, and a yes fills the other field with the same file."""

    P12 = os.path.join("certs", "me.p12")

    def pick(self, field="client", question="trust_contained_ca",
             subjects=("Home CA",)):
        self.c.picked = self.P12
        self.c.open_results = [{"ok": True, "file_name": "me.p12",
                                "question": question,
                                "subjects": list(subjects)}]
        _n, h = self.open()
        h["certs-%s-browse" % field]["click"]()
        return build_scene(self.b)

    def test_trusting_the_ca_in_a_client_file_fills_the_ca_field(self):
        nodes, h = self.pick()
        self.assertIn("also contains the CA certificate Home CA",
                      texts(nodes))
        self.assertEqual(self.c.installed, [])
        h["certs-q-yes"]["click"]()
        nodes, h = build_scene(self.b)
        self.assertEqual(box(nodes, "certs-ca").get("text"), self.P12)
        self.assertTrue(box(nodes, "certs-ca").get("force"))
        self.assertEqual(box(nodes, "certs-client").get("text"), self.P12)
        self.assertEqual(self.c.installed, [])         # not saved yet
        h["certs-save"]["click"]()
        got = self.c.installed[-1]
        self.assertEqual((got["ca_path"], got["client_path"]),
                         (self.P12, self.P12))
        self.assertIsNone(self.b._dialog)

    def test_not_trusting_it_leaves_the_ca_field_empty_and_save_asks_not(
            self):
        _n, h = self.pick()
        h["certs-q-no"]["click"]()
        nodes, h = build_scene(self.b)
        self.assertEqual(box(nodes, "certs-ca").get("text"), "")
        h["certs-save"]["click"]()
        self.assertIs(self.c.installed[-1]["trust_contained_ca"], False)
        self.assertEqual(self.c.installed[-1]["ca_path"], "")

    def test_using_the_client_certificate_in_a_ca_file_fills_that_field(
            self):
        nodes, h = self.pick("ca", "use_contained_client", ["me"])
        self.assertIn("also contains the client certificate me",
                      texts(nodes))
        h["certs-q-yes"]["click"]()
        nodes, _h = build_scene(self.b)
        self.assertEqual(box(nodes, "certs-client").get("text"), self.P12)

    def test_no_question_when_the_other_field_is_chosen_already(self):
        _n, h = self.open()
        h["certs-ca"]["change"]("my-ca.pem")
        self.c.picked = self.P12
        self.c.open_results = [{"ok": True, "file_name": "me.p12",
                                "question": "trust_contained_ca",
                                "subjects": ["Home CA"]}]
        h["certs-client-browse"]["click"]()
        nodes, _h = build_scene(self.b)
        self.assertNotIn("certs-q-yes", ids(nodes))
        self.assertEqual(box(nodes, "certs-ca").get("text"), "my-ca.pem")

    def test_the_password_goes_with_the_file_to_both_fields(self):
        self.c.picked = self.P12
        self.c.open_results = [
            {"ok": False, "needs_password": True, "file_name": "me.p12",
             "password_for": "client", "wrong_password": False},
            {"ok": True, "file_name": "me.p12",
             "question": "trust_contained_ca", "subjects": ["Home CA"]}]
        _n, h = self.open()
        h["certs-client-browse"]["click"]()
        _n, h = build_scene(self.b)
        h["certs-pass"]["submit"]("pw")
        _n, h = build_scene(self.b)
        h["certs-q-yes"]["click"]()
        _n, h = build_scene(self.b)
        h["certs-save"]["click"]()
        got = self.c.installed[-1]
        self.assertEqual((got["ca_password"], got["client_password"]),
                         ("pw", "pw"))


class EntryPointsTest(unittest.TestCase):
    def test_the_sign_in_form_offers_it_for_the_typed_address(self):
        b = browser()
        b.show_login()
        b._login["server"] = "jf.example.com"
        _n, h = build_scene(b)
        h["login-certs"]["click"]()
        self.assertIsNotNone(b._dialog)

    def test_a_server_row_opens_it_and_a_save_reconnects(self):
        b = browser()
        reconnects = []
        b.reconnect_server = lambda uuid, **kw: reconnects.append(
            (uuid, kw.get("switch")))
        row = b._server_row({"uuid": "u1", "name": "Home",
                             "address": SERVER, "connected": True}, 0)
        buttons = row["cells"][-1].children
        certs = next(x for x in buttons if x.id == "sv-certs-0")
        certs.on_click()
        _n, h = build_scene(b)
        h["certs-ca"]["change"]("ca.pem")
        h["certs-save"]["click"]()
        self.assertEqual(b.controller.installed[0]["address"], SERVER)
        self.assertEqual(reconnects, [("u1", False)])

    def test_a_tls_problem_replaces_check_your_details(self):
        b = browser()
        b.controller.add_server = lambda *a, **k: False
        b.controller.problem = "The server requires a client certificate."
        b.show_login()
        b._login.update(server=SERVER, user="u", **{"pass": "p"})
        b._do_login()
        self.assertEqual(b._login_error,
                         "The server requires a client certificate.")

    def test_without_one_the_old_message_stays(self):
        b = browser()
        b.controller.add_server = lambda *a, **k: False
        b.show_login()
        b._login.update(server=SERVER, user="u", **{"pass": "p"})
        b._do_login()
        self.assertIn("check your details", b._login_error)


class GatewayAddressTest(unittest.TestCase):
    """The gateway trims the address the same way for sign-in and for the
    certificates, so a pasted " https://..." works for both."""

    def test_sign_in_gets_the_trimmed_address(self):
        from unittest import mock
        from jellyfin_mpv_shim.mpvtk_browser.gateway import deps
        from jellyfin_mpv_shim.mpvtk_browser.gateway.servers import (
            ServersMixin)

        seen = []
        fake = mock.Mock()
        fake.login = lambda server, *a, **k: seen.append(server) or True
        with mock.patch.object(deps, "clientManager", fake):
            ok = ServersMixin.add_server(
                None, "  %s/jellyfin\n" % SERVER, "u", "p")
        self.assertTrue(ok)
        self.assertEqual(seen, [SERVER + "/jellyfin"])


if __name__ == "__main__":
    unittest.main()
