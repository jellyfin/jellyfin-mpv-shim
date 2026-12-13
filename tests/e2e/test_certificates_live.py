"""The Certificates dialog in the shipped app, against a server that requires
a client certificate.

The unit tests (tests/test_certificates*.py) cover reading files and the
dialog's steps against a fake controller. What only the real app can show
is the whole loop: the dialog opened from the sign-in form, a file chosen
in the system's open-file window, the password asked for by the file's
name, the question about the CA inside it, the connection check through a
proxy that really refuses a wrong certificate, and the sign-in after it --
and, when something is wrong, that the reason is shown, the dialog stays
open for another file and nothing is kept.

The proxy (tests/e2e/_mtls_proxy.py) runs in this process on a free port in
front of JMS_E2E_SERVER, with a throwaway CA made for the run. On Windows,
Browse opens the real open-file window and the test fills it in through
Win32, as a hand would; elsewhere the path is typed into the field (the
Linux window is zenity or kdialog, which the harness does not drive).

It signs in as qa-user. For a server that is not the QA one, name another
account with JMS_E2E_CERTS_USER and JMS_E2E_CERTS_PASSWORD.
"""

import os
import shutil
import sys
import tempfile
import time
import unittest
import urllib.parse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _accounts  # noqa: E402
import _app  # noqa: E402
import _e2e  # noqa: E402
import _flows  # noqa: E402
import _mtls_proxy  # noqa: E402

ACCOUNT = os.environ.get("JMS_E2E_CERTS_USER") or "qa-user"
CERT_FILES = ["ca.custom.pem", "ca.pem", "client.crt.pem", "client.key.pem"]


# -- the Windows open-file window ------------------------------------------

def _user32():
    import ctypes
    from ctypes import wintypes
    u32 = ctypes.windll.user32
    u32.FindWindowW.restype = wintypes.HWND
    u32.FindWindowW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR]
    u32.FindWindowExW.restype = wintypes.HWND
    u32.FindWindowExW.argtypes = [wintypes.HWND, wintypes.HWND,
                                  wintypes.LPCWSTR, wintypes.LPCWSTR]
    u32.SendMessageW.argtypes = [wintypes.HWND, wintypes.UINT,
                                 wintypes.WPARAM, ctypes.c_void_p]
    u32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT,
                                 wintypes.WPARAM, wintypes.LPARAM]
    u32.IsWindow.argtypes = [wintypes.HWND]
    return u32


WM_SETTEXT, WM_CLOSE, WM_COMMAND, IDOK, IDCANCEL = 0x0C, 0x10, 0x111, 1, 2


def choose_in_open_window(title, path, timeout=15):
    """Find the open-file window called ``title``, type ``path`` into its
    file name box and press Open. Returns None, or what went wrong.

    The path must use backslashes: the window calls a "/" an invalid file
    name and answers with a message box."""
    import ctypes
    u32 = _user32()
    path = os.path.normpath(path)
    deadline = time.monotonic() + timeout
    dlg = None
    while not dlg and time.monotonic() < deadline:
        dlg = u32.FindWindowW("#32770", title)
        time.sleep(0.2)
    if not dlg:
        return "no window called %r" % title
    combo = u32.FindWindowExW(u32.FindWindowExW(
        dlg, None, "ComboBoxEx32", None), None, "ComboBox", None)
    box = u32.FindWindowExW(combo, None, "Edit", None)
    buf = ctypes.create_unicode_buffer(path)
    u32.SendMessageW(box, WM_SETTEXT, 0, ctypes.cast(buf, ctypes.c_void_p))
    # Posted, not sent: a message box in answer would block a SendMessage,
    # and this test with it.
    u32.PostMessageW(dlg, WM_COMMAND, IDOK, 0)
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        if not u32.IsWindow(dlg):
            return None
        time.sleep(0.2)
    # Still open: most likely a message box about the name. Close both.
    for name in ("Open", "Otwórz", "Otwieranie"):
        msg = u32.FindWindowW("#32770", name)
        if msg and msg != dlg:
            u32.PostMessageW(msg, WM_CLOSE, 0, 0)
    u32.PostMessageW(dlg, WM_COMMAND, IDCANCEL, 0)
    return "the window did not close"


# -- the tests ---------------------------------------------------------------

@_e2e.require_server
class CertificatesDialogTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.pki = tempfile.mkdtemp(prefix="jms-e2e-pki-")
        _mtls_proxy.make_pki(cls.pki)
        upstream = urllib.parse.urlsplit(_e2e.SERVER)
        cls.proxy = _mtls_proxy.Proxy(
            cls.pki, (upstream.hostname, upstream.port or 80))
        # The server's own path (a server under /jellyfin) is kept.
        cls.address = cls.proxy.address + upstream.path.rstrip("/")

    @classmethod
    def tearDownClass(cls):
        cls.proxy.close()
        shutil.rmtree(cls.pki, ignore_errors=True)

    def file(self, name):
        return os.path.normpath(os.path.join(self.pki, name))

    def setUp(self):
        backend = os.environ.get("JMS_TEST_BACKEND") or "libmpv"
        self.app = _app.App(backend=backend, conf={"close_to_tray": False})
        self.addCleanup(self.app.close)
        self.certs_dir = os.path.join(
            self.app.config_dir, "certs",
            "https_localhost_%d" % self.proxy.port)
        self.app.start()
        self.app.wait_for(lambda f: _app.shown(f, "login-server"),
                          timeout=60, what="the sign-in form")
        self.app.type_into("login-server", self.address)
        self.app.click("login-certs")
        self.wait_shown("certs-client")

    # helpers

    def text(self):
        return " ".join(_app.texts(self.app.frame()))

    def wait_text(self, needle, timeout=30):
        self.app.wait_for(lambda f: needle in " ".join(_app.texts(f)),
                          timeout=timeout, what=repr(needle))

    def wait_shown(self, node_id, timeout=30):
        self.app.wait_for(lambda f: _app.shown(f, node_id), timeout=timeout,
                          what=node_id)

    def set_field(self, field, text):
        if _app.fields(self.app.frame()).get(field):
            self.app.clear_field(field)
        self.app.type_into(field, text)

    def saved(self):
        if not os.path.isdir(self.certs_dir):
            return []
        return sorted(os.listdir(self.certs_dir))

    def assert_refused(self, needle):
        """Save failed: the reason is shown, the dialog is back on its
        files so another one can be chosen, and nothing is kept."""
        self.wait_text(needle)
        frame = self.app.frame()
        self.assertTrue(_app.shown(frame, "certs-client")
                        and _app.shown(frame, "certs-save"),
                        "the dialog did not stay open on the files")
        self.assertEqual([], self.saved())

    def enter_password(self, file_name):
        self.wait_text("Enter the password for %s" % file_name)
        self.app.type_into("certs-pass", _mtls_proxy.PASSWORD, masked=True)
        self.app.key("ENTER")

    def choose_client_file(self, path):
        """Browse on Windows, where the harness can drive the window, and
        True; typed elsewhere, and False. A browsed file is read at once,
        so a locked one brings up its password before anything else."""
        frame = self.app.frame()
        if sys.platform != "win32" or not _app.shown(
                frame, "certs-client-browse"):
            self.set_field("certs-client", path)
            return False
        self.app.click("certs-client-browse")
        problem = choose_in_open_window("Choose the client certificate",
                                        path)
        self.assertIsNone(problem, problem)
        return True

    def wrong_then_right_password(self, file_name):
        app = self.app
        self.wait_text("Enter the password for %s" % file_name)
        app.type_into("certs-pass", "nope", masked=True)
        app.click("certs-pass-ok")
        self.wait_text("Wrong password for %s" % file_name)
        self.assertFalse(_app.fields(app.frame()).get("certs-pass"),
                         "the box still holds the wrong password")
        app.type_into("certs-pass", _mtls_proxy.PASSWORD, masked=True)
        app.key("ENTER")

    # tests

    def test_a_certificate_without_its_key_is_refused(self):
        self.set_field("certs-client", self.file("cert-only.pem"))
        self.app.click("certs-save")
        self.assert_refused("must hold both a certificate and its private "
                            "key")

    def test_a_client_certificate_from_another_ca_is_refused(self):
        self.set_field("certs-ca", self.file("ca.crt"))
        self.set_field("certs-client", self.file("other-client.p12"))
        self.app.click("certs-save")
        self.enter_password("other-client.p12")
        self.assert_refused("may not accept this client certificate")
        self.assertTrue(self.proxy.refused,
                        "the proxy saw no refused handshake")

    def test_not_trusting_the_ca_in_the_file_is_refused_then_yes_saves(
            self):
        """The question at Save, for a typed path: No, and the proxy's
        certificate is not trusted; Save again asks again, and Yes saves."""
        app = self.app
        self.set_field("certs-client", self.file("client.p12"))
        app.click("certs-save")
        self.enter_password("client.p12")
        self.wait_text(_mtls_proxy.CA_NAME)
        app.click("certs-q-no")
        self.assert_refused("certificate is not trusted")
        app.click("certs-save")
        self.wait_shown("certs-q-yes")
        app.click("certs-q-yes")
        app.wait_for(lambda f: not _app.shown(f, "certs-client")
                     and not _app.shown(f, "certs-q-yes"),
                     timeout=30, what="the dialog to close")
        self.assertEqual(CERT_FILES, self.saved())

    def test_one_p12_with_a_password_and_its_ca_then_sign_in(self):
        app = self.app
        self.assertFalse(_app.shown(app.frame(), "certs-pass"),
                         "a password box before any file needs one")
        path = self.file("client.p12")
        if self.choose_client_file(path):
            # Browsed: the password is asked for right away, by the file's
            # name, a wrong one first; then the CA inside the file. Yes
            # puts the same file in the CA field, so the form shows what
            # Save will keep, and Save asks nothing more.
            self.wrong_then_right_password("client.p12")
            self.wait_text(_mtls_proxy.CA_NAME)
            self.assertEqual([], self.saved())
            app.click("certs-q-yes")
            # A path the app pushes in is not among the fields the renderer
            # lists as edited; it is in the text on screen -- twice now.
            app.wait_for(lambda f: _app.texts(f).count(path) == 2
                         and not _app.shown(f, "certs-q-yes"), timeout=10,
                         what="the chosen file in both fields")
            app.click("certs-save")
        else:
            # Typed: there is no moment the typing is done, so Save asks.
            app.click("certs-save")
            self.wrong_then_right_password("client.p12")
            self.wait_text(_mtls_proxy.CA_NAME)
            app.click("certs-q-yes")

        # Gone from the files AND from the question: the files are hidden
        # while the question is up, too.
        app.wait_for(lambda f: not _app.shown(f, "certs-client")
                     and not _app.shown(f, "certs-q-yes"),
                     timeout=30, what="the dialog to close")
        self.assertIn("Certificates saved.", self.text())
        self.assertEqual(CERT_FILES, self.saved())

        # Sign in through the proxy, which only lets the client
        # certificate from its own CA through.
        app.type_into("login-user", ACCOUNT)
        password = os.environ.get("JMS_E2E_CERTS_PASSWORD")
        if password is None:
            password = _accounts.password_for(ACCOUNT, _e2e.SERVER)
        app.type_into("login-pass", password, masked=True)
        app.key("ENTER")
        self.wait_shown("row-libs", 60)
        self.assertIn(_mtls_proxy.CLIENT_NAME, self.proxy.accepted)

        # Settings > Servers > Certificates lists what was kept, and Save
        # with nothing new chosen just closes.
        _flows.open_settings_tab(app, "servers")
        self.wait_shown("sv-certs-0")
        app.click("sv-certs-0")
        self.wait_text(_mtls_proxy.CA_NAME)
        self.wait_text(_mtls_proxy.CLIENT_NAME)
        app.click("certs-save")
        app.wait_for(lambda f: not _app.shown(f, "certs-save"), timeout=10,
                     what="the dialog to close")
        self.assertEqual(CERT_FILES, self.saved())


if __name__ == "__main__":
    unittest.main()
