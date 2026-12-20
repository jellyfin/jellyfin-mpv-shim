"""How every request to a Jellyfin server is told about TLS.

A private CA is a server-side choice and needs no client certificate: the
apiclient (>=1.21.0, `configuration.tls_verify`) verifies against
`auth.tls_server_ca` whenever it is set, so the factory must set it on its own.

**One rule, `utils.server_tls`, for every request**, the apiclient's and the
ones made beside it (the browse connection, artwork, downloads, MPRIS cover
art, cast backdrops). Each of those once decided for itself, from
`ignore_ssl_cert` alone or from nothing, so with a private CA sign-in worked
and the library, every image and every download failed verification.
"""

if __name__ == "__main__":
    import os
    import sys

    sys.path.insert(0, os.path.dirname(
        os.path.dirname(os.path.abspath(__file__))))

import ast
import os
import sys
import unittest
from unittest import mock

sys.argv = [sys.argv[0]]

import jellyfin_mpv_shim.clients as clients  # noqa: E402


class ServerCaTest(unittest.TestCase):
    def factory(self, **settings):
        values = dict(tls_client_cert=None, tls_client_key=None,
                      tls_server_ca=None, ignore_ssl_cert=False)
        values.update(settings)
        with mock.patch.multiple(clients.settings, **values):
            return clients.ClientManager.client_factory(
                mock.Mock(device_name="d", device_id="id"))

    def test_a_ca_without_a_client_certificate_is_used(self):
        client = self.factory(tls_server_ca="/tmp/ca.pem")
        self.assertEqual("/tmp/ca.pem",
                         client.config.data.get("auth.tls_server_ca"))

    def test_with_a_client_certificate_too(self):
        client = self.factory(tls_server_ca="/tmp/ca.pem",
                              tls_client_cert="c.pem", tls_client_key="k.pem")
        self.assertEqual("/tmp/ca.pem",
                         client.config.data.get("auth.tls_server_ca"))
        self.assertEqual("c.pem", client.config.data["auth.tls_client_cert"])



SETTINGS = dict(tls_client_cert=None, tls_client_key=None,
                tls_server_ca=None, ignore_ssl_cert=False)


def tls_settings(**values):
    from jellyfin_mpv_shim.conf import settings
    return mock.patch.multiple(settings, **dict(SETTINGS, **values))


class TheRuleTest(unittest.TestCase):
    def test_what_a_request_is_told(self):
        from jellyfin_mpv_shim.utils import server_tls
        for given, want in (
                ({}, (True, None)),
                ({"tls_server_ca": "/ca.pem"}, ("/ca.pem", None)),
                ({"ignore_ssl_cert": True, "tls_server_ca": "/ca.pem"},
                 (False, None)),
                ({"tls_client_cert": "c.pem", "tls_client_key": "k.pem"},
                 (True, ("c.pem", "k.pem"))),
                ({"tls_client_cert": "both.pem"}, (True, "both.pem"))):
            with self.subTest(given), tls_settings(**given):
                self.assertEqual(want, server_tls())


class TheBrowseConnectionTest(unittest.TestCase):
    def test_it_trusts_the_ca_and_presents_the_certificate(self):
        from jellyfin_apiclient_python.configuration import tls_verify
        from jellyfin_mpv_shim.mpvtk_browser.repository import ServerConn
        with tls_settings(tls_server_ca="/ca.pem", tls_client_cert="c.pem",
                          tls_client_key="k.pem"):
            conn = ServerConn({"uuid": "u", "address": "https://h",
                               "user_id": "me", "token": "t"}, "dev", "p")
        self.addCleanup(conn.stop)
        self.assertEqual("/ca.pem", tls_verify(conn.client.config.data))
        self.assertEqual(("c.pem", "k.pem"), conn.client.http.session.cert)

    def test_ignore_ssl_cert_still_turns_verification_off(self):
        from jellyfin_apiclient_python.configuration import tls_verify
        from jellyfin_mpv_shim.mpvtk_browser.repository import ServerConn
        with tls_settings(ignore_ssl_cert=True, tls_server_ca="/ca.pem"):
            conn = ServerConn({"uuid": "u", "address": "https://h",
                               "user_id": "me", "token": "t"}, "dev", "p")
        self.addCleanup(conn.stop)
        self.assertIs(False, tls_verify(conn.client.config.data))


class TheRequestsBesideTheApiclientTest(unittest.TestCase):
    def test_mpris_cover_art(self):
        from jellyfin_mpv_shim import mpris
        seen = {}

        def get(url, **kw):
            seen.update(kw)
            raise RuntimeError("stop here")
        client = mock.Mock()
        client.jellyfin.artwork.return_value = "https://h/Items/i/Images"
        client.config.data = {"auth.server": "https://h"}
        with tls_settings(tls_server_ca="/ca.pem", tls_client_cert="c.pem",
                          tls_client_key="k.pem"), \
                self.assertRaises(RuntimeError):
            mpris.fetch_art(client, "i", "tag", directory=os.devnull + "x",
                            get=get)
        self.assertEqual(("/ca.pem", ("c.pem", "k.pem")),
                         (seen.get("verify"), seen.get("cert")))

    def test_cast_backdrops(self):
        from jellyfin_mpv_shim.mpvtk_browser import cast
        with tls_settings(tls_server_ca="/ca.pem"), \
                mock.patch("requests.get",
                           side_effect=RuntimeError) as get:
            cast._fetch_image("https://h/Items/i/Images/Backdrop")
        self.assertEqual("/ca.pem", get.call_args.kwargs.get("verify"))

    def test_artwork(self):
        import tempfile
        from jellyfin_mpv_shim.mpvtk_browser.thumbnails import ThumbnailStore
        with tempfile.TemporaryDirectory() as d:
            with tls_settings(tls_server_ca="/ca.pem",
                              tls_client_cert="c.pem", tls_client_key="k.pem"):
                store = ThumbnailStore(d)
            with mock.patch.object(store._session, "get",
                                   side_effect=RuntimeError) as get, \
                    self.assertRaises(RuntimeError):
                store._fetch("https://h/Items/i/Images/Primary")
            self.assertEqual("/ca.pem", get.call_args.kwargs.get("verify"))
            self.assertEqual(("c.pem", "k.pem"), store._session.cert)


class NothingDecidesForItselfTest(unittest.TestCase):
    """The TLS settings are read in one place. A module that reads them
    itself is how six request sites came to ignore the CA."""

    ROOT = os.path.join(os.path.dirname(os.path.dirname(
        os.path.abspath(__file__))), "jellyfin_mpv_shim")
    #: Where the settings may be named: their definition, the rule, the
    #: settings screen, and mpv's own options (mpv takes the CA by file).
    MAY = {"conf.py", "utils.py", "mpv_options.py",
           os.path.join("mpvtk_browser", "config.py")}
    NAMES = {"ignore_ssl_cert", "tls_server_ca", "tls_client_cert",
             "tls_client_key"}

    def test_only_the_rule_reads_the_tls_settings(self):
        found = []
        for base, _dirs, files in os.walk(self.ROOT):
            for name in files:
                if not name.endswith(".py"):
                    continue
                path = os.path.join(base, name)
                rel = os.path.relpath(path, self.ROOT)
                if rel in self.MAY:
                    continue
                with open(path, encoding="utf-8") as fh:
                    tree = ast.parse(fh.read())
                for node in ast.walk(tree):
                    if (isinstance(node, ast.Attribute)
                            and node.attr in self.NAMES):
                        found.append("%s:%d %s" % (rel, node.lineno,
                                                   node.attr))
        self.assertEqual([], found, "read utils.server_tls (or "
                         "apply_server_tls for an apiclient config) instead")


if __name__ == "__main__":
    unittest.main()
