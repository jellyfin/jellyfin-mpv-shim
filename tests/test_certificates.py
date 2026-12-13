"""Per-server CA and client certificates (jellyfin_mpv_shim/certificates.py).

The rule under test above all: a server's material is used for that server's
origin only. Another host, another port, plain http, or a redirect away from
the server gets the default verification and no client certificate.
"""

if __name__ == "__main__":
    import os
    import sys

    sys.path.insert(0, os.path.dirname(
        os.path.dirname(os.path.abspath(__file__))))

import datetime
import os
import ssl
import sys
import unittest
from unittest import mock

from tests import _tmpdirs

sys.argv = [sys.argv[0]]      # importing the shim reaches args.get_args()

import requests                                       # noqa: E402
from cryptography import x509                         # noqa: E402
from cryptography.hazmat.primitives import hashes     # noqa: E402
from cryptography.hazmat.primitives import serialization  # noqa: E402
from cryptography.hazmat.primitives.asymmetric import ec  # noqa: E402
from cryptography.hazmat.primitives.serialization import pkcs12  # noqa: E402
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID  # noqa: E402

from jellyfin_mpv_shim import certificates            # noqa: E402
from jellyfin_mpv_shim.conf import settings           # noqa: E402

SERVER = "https://jf.example.com:8920"
OTHER = "https://other.example.com"


def _name(cn):
    return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, cn)])


def _make_cert(cn, issuer_key=None, issuer_name=None, ca=False, eku=None,
               days=30):
    key = ec.generate_private_key(ec.SECP256R1())
    now = datetime.datetime.now(datetime.timezone.utc)
    builder = (x509.CertificateBuilder()
               .subject_name(_name(cn))
               .issuer_name(issuer_name or _name(cn))
               .public_key(key.public_key())
               .serial_number(x509.random_serial_number())
               .not_valid_before(now - datetime.timedelta(days=1))
               .not_valid_after(now + datetime.timedelta(days=days))
               .add_extension(x509.BasicConstraints(ca=ca, path_length=None),
                              critical=True))
    if eku:
        builder = builder.add_extension(x509.ExtendedKeyUsage(eku),
                                        critical=False)
    cert = builder.sign(issuer_key or key, hashes.SHA256())
    return key, cert


class Pki:
    """A CA and a client certificate it signed, written in every format."""

    def __init__(self, directory):
        self.dir = directory
        self.ca_key, self.ca = _make_cert("Test CA", ca=True)
        self.key, self.cert = _make_cert(
            "client", self.ca_key, self.ca.subject,
            eku=[ExtendedKeyUsageOID.CLIENT_AUTH])

    def path(self, name, data):
        p = os.path.join(self.dir, name)
        with open(p, "wb") as fh:
            fh.write(data)
        return p

    def ca_pem(self):
        return self.path("ca.pem", self.ca.public_bytes(
            serialization.Encoding.PEM))

    def ca_der(self):
        return self.path("ca.der", self.ca.public_bytes(
            serialization.Encoding.DER))

    def key_pem(self, password=None):
        enc = (serialization.BestAvailableEncryption(password.encode())
               if password else serialization.NoEncryption())
        return self.key.private_bytes(serialization.Encoding.PEM,
                                      serialization.PrivateFormat.PKCS8, enc)

    def client_pem(self, password=None):
        return self.path("client.pem", self.cert.public_bytes(
            serialization.Encoding.PEM) + self.key_pem(password))

    def client_p12(self, password=None, name="client.p12"):
        enc = (serialization.BestAvailableEncryption(password.encode())
               if password else serialization.NoEncryption())
        return self.path(name, pkcs12.serialize_key_and_certificates(
            b"client", self.key, self.cert, [self.ca], enc))


class CertsCase(unittest.TestCase):
    """A clean config dir, no saved servers, and settings restored."""

    def setUp(self):
        self.conf = _tmpdirs.tmpdir("jms-certs-")
        self.files = _tmpdirs.tmpdir("jms-certfiles-")
        self.pki = Pki(self.files)
        patches = [
            mock.patch.object(certificates.conffile, "confdir",
                              lambda app: self.conf),
            mock.patch.object(certificates, "_saved_server_origins",
                              lambda: set()),
            mock.patch.object(certificates, "_registered", set()),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self._saved = {}
        self.set(ignore_ssl_cert=False, tls_client_cert=None,
                 tls_client_key=None, tls_server_ca=None)

    def tearDown(self):
        for k, v in self._saved.items():
            setattr(settings, k, v)

    def set(self, **kw):
        for k, v in kw.items():
            self._saved.setdefault(k, getattr(settings, k))
            setattr(settings, k, v)

    def install(self, address=SERVER, ca=True, client=True):
        staged = certificates.stage(
            address,
            ca_path=self.pki.ca_pem() if ca else None,
            client_path=self.pki.client_p12() if client else None)
        return certificates.commit(staged)


class OriginTest(CertsCase):
    def test_default_port_is_the_same_origin(self):
        self.assertEqual(certificates.tls_origin("https://h"),
                         certificates.tls_origin("https://H:443/x"))

    def test_websocket_shares_the_https_origin(self):
        self.assertEqual(certificates.tls_origin("wss://h:8920/socket"),
                         certificates.tls_origin("https://h:8920"))

    def test_plain_http_has_no_tls_origin(self):
        self.assertIsNone(certificates.tls_origin("http://h"))
        self.assertIsNone(certificates.server_dir("http://h"))

    def test_garbage_is_not_an_origin(self):
        self.assertIsNone(certificates.tls_origin("https://h:notaport"))
        self.assertIsNone(certificates.tls_origin(""))
        self.assertIsNone(certificates.tls_origin(None))


class ScopeTest(CertsCase):
    """Material reaches the server's own origin and nothing else."""

    def setUp(self):
        super().setUp()
        self.material = self.install()

    def test_the_server_gets_its_material(self):
        m = certificates.material_for(SERVER + "/Items")
        self.assertEqual(m, self.material)
        self.assertTrue(m.ca_file and m.client_cert)

    def test_nothing_for_other_hosts_ports_and_schemes(self):
        for url in (OTHER, "https://jf.example.com/",
                    "https://jf.example.com:8921/",
                    "http://jf.example.com:8920/",
                    "https://evil.jf.example.com:8920/"):
            with self.subTest(url=url):
                self.assertFalse(certificates.material_for(url))
                self.assertEqual(certificates.mpv_properties(url), {})

    def test_mpv_gets_the_files_for_the_server(self):
        props = certificates.mpv_properties(SERVER + "/Videos/1/stream")
        self.assertEqual(props["tls-ca-file"], self.material.ca_file)
        self.assertEqual(props["tls-cert-file"], self.material.cert_file)
        self.assertEqual(props["tls-key-file"], self.material.key_file)
        self.assertIs(props["tls-verify"], True)

    def test_ignore_ssl_cert_turns_mpv_verification_off(self):
        self.set(ignore_ssl_cert=True)
        self.assertIs(certificates.mpv_properties(SERVER)["tls-verify"],
                      False)


class LegacySettingsTest(CertsCase):
    def setUp(self):
        super().setUp()
        self.set(tls_client_cert="c.pem", tls_client_key="k.pem",
                 tls_server_ca="ca.pem")

    def test_legacy_material_is_for_known_servers_only(self):
        self.assertFalse(certificates.material_for(SERVER))
        certificates.register_server(SERVER)
        m = certificates.material_for(SERVER)
        self.assertEqual(m.client_cert, ("c.pem", "k.pem"))
        self.assertEqual(m.ca_file, "ca.pem")
        self.assertFalse(certificates.material_for(OTHER))

    def test_a_cert_without_its_key_is_not_used(self):
        self.set(tls_client_key=None)
        certificates.register_server(SERVER)
        self.assertIsNone(certificates.material_for(SERVER).client_cert)

    def test_own_files_win_over_legacy(self):
        certificates.register_server(SERVER)
        own = self.install()
        self.assertEqual(certificates.material_for(SERVER), own)


class ImportTest(CertsCase):
    def test_ca_formats(self):
        for path in (self.pki.ca_pem(), self.pki.ca_der(),
                     self.pki.client_p12(name="ca.p12")):
            with self.subTest(path=os.path.basename(path)):
                certs = certificates.load_ca(path)
                self.assertIn(self.pki.ca, certs)

    def test_client_pkcs12_with_and_without_password(self):
        key, cert, chain = certificates.load_client(self.pki.client_p12())
        self.assertEqual(cert, self.pki.cert)
        p12 = self.pki.client_p12("secret", "locked.p12")
        with self.assertRaises(certificates.PasswordRequired) as cm:
            certificates.load_client(p12)
        self.assertFalse(cm.exception.wrong_password)
        with self.assertRaises(certificates.PasswordRequired) as cm:
            certificates.load_client(p12, "wrong")
        self.assertTrue(cm.exception.wrong_password)
        _key, cert, _chain = certificates.load_client(p12, "secret")
        self.assertEqual(cert, self.pki.cert)

    def test_client_pem_needs_the_key_in_the_same_file(self):
        _k, cert, _c = certificates.load_client(self.pki.client_pem())
        self.assertEqual(cert, self.pki.cert)
        cert_only = self.pki.path("c.crt", self.pki.cert.public_bytes(
            serialization.Encoding.PEM))
        with self.assertRaises(certificates.CertificateError) as cm:
            certificates.load_client(cert_only)
        self.assertIn("both a certificate and its private key",
                      str(cm.exception))
        # A key file alone is not a client certificate either.
        key_only = self.pki.path("c.key", self.pki.key_pem())
        with self.assertRaises(certificates.CertificateError):
            certificates.load_client(key_only)

    def test_encrypted_pem_key(self):
        path = self.pki.client_pem("pw")
        with self.assertRaises(certificates.PasswordRequired):
            certificates.load_client(path)
        certificates.load_client(path, "pw")

    def test_key_must_match_the_cert(self):
        other_key, _ = _make_cert("x")
        bad = self.pki.path("bad.pem", self.pki.cert.public_bytes(
            serialization.Encoding.PEM) + other_key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption()))
        with self.assertRaises(certificates.CertificateError):
            certificates.load_client(bad)

    def test_server_only_certificate_is_refused(self):
        key, cert = _make_cert("srv", self.pki.ca_key, self.pki.ca.subject,
                               eku=[ExtendedKeyUsageOID.SERVER_AUTH])
        path = self.pki.path("srv.p12", pkcs12.serialize_key_and_certificates(
            b"srv", key, cert, None, serialization.NoEncryption()))
        with self.assertRaises(certificates.CertificateError):
            certificates.load_client(path)

    def test_not_a_certificate(self):
        path = self.pki.path("junk.pem", b"-----BEGIN NOTHING-----\nxx\n")
        with self.assertRaises(certificates.CertificateError):
            certificates.load_ca(path)
        with self.assertRaises(certificates.CertificateError):
            certificates.load_ca(os.path.join(self.files, "missing.pem"))


class OpenFileTest(CertsCase):
    """open_file: a picked file read at once, so the dialog can ask for its
    password before Save. It keeps nothing and asks no server."""

    def test_a_file_without_a_password_opens(self):
        r = certificates.open_file("client", self.pki.client_p12())
        self.assertTrue(r.ok)
        self.assertEqual(r.file_name, "client.p12")

    def test_a_locked_file_asks_then_says_wrong_then_opens(self):
        p12 = self.pki.client_p12("secret", "me.p12")
        r = certificates.open_file("client", p12)
        self.assertFalse(r.ok)
        self.assertTrue(r.needs_password)
        self.assertFalse(r.wrong_password)
        self.assertEqual((r.password_for, r.file_name), ("client", "me.p12"))
        self.assertEqual(r.message, "Enter the password for me.p12.")
        r = certificates.open_file("client", p12, "nope")
        self.assertTrue(r.needs_password and r.wrong_password)
        self.assertEqual(r.message, "Wrong password for me.p12.")
        self.assertTrue(certificates.open_file("client", p12, "secret").ok)

    def test_a_locked_pem_key_asks_too(self):
        r = certificates.open_file("client", self.pki.client_pem("pw"))
        self.assertTrue(r.needs_password)
        self.assertTrue(certificates.open_file(
            "client", self.pki.client_pem("pw"), "pw").ok)

    def test_a_client_file_without_its_key_says_so_at_once(self):
        cert_only = self.pki.path("c.crt", self.pki.cert.public_bytes(
            serialization.Encoding.PEM))
        r = certificates.open_file("client", cert_only)
        self.assertFalse(r.ok or r.needs_password)
        self.assertIn("both a certificate and its private key", r.message)
        # The same file is a fine CA field file: no key needed there.
        self.assertTrue(certificates.open_file("ca", self.pki.ca_pem()).ok)

    def test_junk_and_missing_files_say_why(self):
        junk = self.pki.path("junk.p12", b"not a certificate")
        self.assertFalse(certificates.open_file("ca", junk).ok)
        r = certificates.open_file("ca", os.path.join(self.files, "no.pem"))
        self.assertFalse(r.ok)
        self.assertIn("Could not read the file", r.message)

    def test_a_client_file_with_its_ca_asks_to_trust_it(self):
        r = certificates.open_file("client", self.pki.client_p12(), None,
                                   SERVER)
        self.assertTrue(r.ok)
        self.assertEqual(r.question, certificates.TRUST_CONTAINED_CA)
        self.assertEqual(r.subjects, ["Test CA"])

    def test_not_when_that_ca_is_trusted_for_the_server_already(self):
        self.install(client=False)
        r = certificates.open_file("client", self.pki.client_p12(), None,
                                   SERVER)
        self.assertTrue(r.ok)
        self.assertIsNone(r.question)

    def test_a_ca_file_with_a_client_certificate_asks_to_use_it(self):
        r = certificates.open_file("ca", self.pki.client_p12(), None,
                                   SERVER)
        self.assertTrue(r.ok)
        self.assertEqual(r.question, certificates.USE_CONTAINED_CLIENT)
        self.assertEqual(r.subjects, ["client"])
        plain = certificates.open_file("ca", self.pki.ca_pem(), None,
                                       SERVER)
        self.assertTrue(plain.ok)
        self.assertIsNone(plain.question)

    def test_nothing_is_kept(self):
        certificates.open_file("client", self.pki.client_p12())
        self.assertFalse(certificates.material_for(
            "https://jf.example.com:8920/"))
        root = certificates.certs_root()
        self.assertEqual([], os.listdir(root) if os.path.isdir(root) else [])


class WithoutCryptographyTest(CertsCase):
    """cryptography is optional (CONTRIBUTING.md): without it a file cannot
    be added and says why, and files kept already go on working."""

    def setUp(self):
        super().setUp()
        self.install()                       # kept while it was there
        patcher = mock.patch.object(certificates, "available",
                                    return_value=False)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_a_file_cannot_be_read_and_says_which_package(self):
        r = certificates.open_file("client", self.pki.client_p12())
        self.assertFalse(r.ok or r.needs_password)
        self.assertIn('"cryptography"', r.message)
        r = certificates.install(SERVER, client_path=self.pki.client_p12(),
                                 check=False)
        self.assertFalse(r.ok)
        self.assertIn('"cryptography"', r.message)

    def test_kept_files_are_still_used(self):
        m = certificates.material_for(SERVER)
        self.assertTrue(m.ca_file and m.cert_file and m.key_file)

    def test_the_summary_names_the_kept_files(self):
        info = certificates.summary(SERVER)
        self.assertEqual(info["ca"], [{"subject": "ca.custom.pem"}])
        self.assertEqual(info["client"], {"subject": "client.crt.pem"})


class StoreTest(CertsCase):
    def test_staged_files_are_not_used_until_commit(self):
        staged = certificates.stage(SERVER, ca_path=self.pki.ca_pem())
        self.assertFalse(certificates.material_for(SERVER))
        self.assertTrue(staged.material.ca_file)
        certificates.discard(staged)
        self.assertFalse(os.path.exists(staged.directory))
        self.assertFalse(certificates.material_for(SERVER))

    def test_bundle_holds_the_custom_ca_and_public_roots(self):
        m = self.install(client=False)
        with open(m.ca_file, "rb") as fh:
            data = fh.read()
        # Custom CA first, then the public roots (counted, not parsed:
        # certifi carries a root newer cryptography warns about).
        first = x509.load_pem_x509_certificate(data)
        self.assertEqual(first, self.pki.ca)
        self.assertGreater(data.count(b"-----BEGIN CERTIFICATE-----"), 10)
        # And it loads as a real verify bundle.
        ssl.create_default_context(cafile=m.ca_file)

    def test_replacing_one_part_keeps_the_other(self):
        self.install()
        staged = certificates.stage(SERVER, ca_path=self.pki.ca_der())
        m = certificates.commit(staged)
        self.assertTrue(m.ca_file and m.client_cert)

    def test_remove(self):
        self.install()
        certificates.remove(SERVER, ca=True, client=False)
        m = certificates.material_for(SERVER)
        self.assertIsNone(m.ca_file)
        self.assertTrue(m.client_cert)
        certificates.remove(SERVER, client=True)
        self.assertFalse(os.path.exists(certificates.server_dir(SERVER)))

    @unittest.skipIf(sys.platform == "win32", "POSIX permissions")
    def test_key_is_owner_only(self):
        m = self.install()
        self.assertEqual(os.stat(m.key_file).st_mode & 0o777, 0o600)

    def test_http_address_is_refused(self):
        with self.assertRaises(certificates.CertificateError):
            certificates.stage("http://jf.example.com",
                               ca_path=self.pki.ca_pem())

    def test_summary(self):
        self.install()
        info = certificates.summary(SERVER)
        self.assertIn("Test CA", info["ca"][0]["subject"])
        self.assertIn("client", info["client"]["subject"])


class _Recorder(requests.adapters.HTTPAdapter):
    """Stands in for the network: records what reached the wire."""

    sent = []
    #: What the "server" answers: a status and body, or an exception.
    status = 200
    body = b""
    error = None

    def send(self, request, **kwargs):
        _Recorder.sent.append((request.url, kwargs.get("verify"),
                               kwargs.get("cert")))
        if _Recorder.error is not None:
            raise _Recorder.error
        resp = requests.Response()
        resp.status_code = _Recorder.status
        resp.url = request.url
        resp.request = request
        resp._content = _Recorder.body
        return resp


class SessionTest(CertsCase):
    def setUp(self):
        super().setUp()
        self.material = self.install()
        _Recorder.sent = []
        _Recorder.status, _Recorder.body, _Recorder.error = 200, b"", None
        # Both adapters end in HTTPAdapter.send; record there.
        p = mock.patch.object(requests.adapters.HTTPAdapter, "send",
                              _Recorder.send)
        p.start()
        self.addCleanup(p.stop)

    def _sent(self, session, url, **kw):
        session.get(url, **kw)
        return _Recorder.sent[-1]

    def test_server_origin_gets_cert_and_ca(self):
        s = certificates.secure_session(requests.Session(), SERVER)
        _url, verify, cert = self._sent(s, SERVER + "/System/Info")
        self.assertEqual(verify, self.material.ca_file)
        self.assertEqual(cert, self.material.client_cert)

    def test_other_host_on_the_same_session_gets_neither(self):
        s = certificates.secure_session(requests.Session(), SERVER)
        # Even when the caller (the apiclient) passes our CA explicitly.
        _url, verify, cert = self._sent(s, OTHER + "/x",
                                        verify=self.material.ca_file)
        self.assertIs(verify, True)
        self.assertIsNone(cert)

    def test_session_wide_cert_is_dropped(self):
        s = requests.Session()
        s.cert = self.material.client_cert
        s.verify = self.material.ca_file
        certificates.secure_session(s, SERVER)
        _url, verify, cert = self._sent(s, OTHER)
        self.assertIsNone(cert)
        self.assertIs(verify, True)

    def test_default_port_spelling_matches(self):
        addr = "https://jf.example.com"
        m = self.install(addr)
        s = certificates.secure_session(requests.Session(), addr)
        for url in ("https://jf.example.com/a", "https://jf.example.com:443/a"):
            with self.subTest(url=url):
                self.assertEqual(self._sent(s, url)[2], m.client_cert)

    def test_module_get(self):
        certificates.get(SERVER + "/Items/1/Download")
        self.assertEqual(_Recorder.sent[-1][2], self.material.client_cert)
        certificates.get(OTHER + "/image.jpg")
        self.assertIsNone(_Recorder.sent[-1][2])
        self.assertIs(_Recorder.sent[-1][1], True)

    def test_ignore_ssl_cert_is_for_the_server_only(self):
        self.set(ignore_ssl_cert=True)
        certificates.get(SERVER)
        self.assertIs(_Recorder.sent[-1][1], False)
        certificates.get(OTHER)
        self.assertIs(_Recorder.sent[-1][1], True)


class ServersSessionTest(SessionTest):
    """One session for several servers (the thumbnail store)."""

    def test_each_server_gets_its_own_and_others_get_none(self):
        second = "https://b.example.com"
        m2 = self.install(second, client=False)
        s = certificates.servers_session([SERVER, second])
        self.assertEqual(self._sent(s, SERVER + "/i")[2],
                         self.material.client_cert)
        _u, verify, cert = self._sent(s, second + "/i")
        self.assertEqual(verify, m2.ca_file)
        self.assertIsNone(cert)
        _u, verify, cert = self._sent(s, "https://cdn.example.net/i.jpg")
        self.assertIs(verify, True)
        self.assertIsNone(cert)

    def test_thumbnail_store_follows_the_servers(self):
        from jellyfin_mpv_shim.mpvtk_browser.thumbnails import ThumbnailStore
        store = ThumbnailStore(_tmpdirs.tmpdir("jms-thumbs-"), workers=1)
        self.addCleanup(store.shutdown)
        first = store._session
        store.set_auth({("https", "jf.example.com", 8920): "h"})
        self.assertIsNot(store._session, first)
        self.assertEqual(self._sent(store._session, SERVER + "/i")[2],
                         self.material.client_cert)
        # Same servers again (a token refresh): the session is kept.
        kept = store._session
        store.set_auth({("https", "jf.example.com", 8920): "h2"})
        self.assertIs(store._session, kept)
        # Signed out: the certificate is no longer sent there.
        store.set_auth({})
        self.assertIsNone(self._sent(store._session, SERVER + "/i")[2])


class LiveLookupTest(SessionTest):
    """Sessions built before a change pick it up on the next request."""

    def test_certificates_added_later_are_used(self):
        addr = "https://later.example.com"
        s = certificates.servers_session([addr])
        self.assertIsNone(self._sent(s, addr + "/i")[2])
        m = self.install(addr)
        self.assertEqual(self._sent(s, addr + "/i")[2], m.client_cert)
        certificates.remove(addr, client=True)
        self.assertIsNone(self._sent(s, addr + "/i")[2])

    def test_staged_material_stays_fixed(self):
        staged = certificates.stage(SERVER, ca_path=self.pki.ca_der())
        s = certificates.secure_session(requests.Session(), SERVER,
                                        staged.material)
        self.assertEqual(self._sent(s, SERVER)[1], staged.material.ca_file)
        certificates.discard(staged)


class InstallTest(SessionTest):
    def test_check_connection_answers(self):
        self.assertIsNone(certificates.check_connection(SERVER))
        self.assertTrue(_Recorder.sent[-1][0].endswith("/System/Info/Public"))
        _Recorder.status = 401        # any Jellyfin answer means TLS is fine
        self.assertIsNone(certificates.check_connection(SERVER))
        _Recorder.status = 400
        _Recorder.body = (b"<html>400 Bad Request No required SSL "
                          b"certificate was sent</html>")
        self.assertIn("requires a client certificate",
                      certificates.check_connection(SERVER))
        _Recorder.status, _Recorder.body = 495, b""
        self.assertIn("rejected", certificates.check_connection(SERVER))
        _Recorder.status = 200
        _Recorder.error = requests.exceptions.SSLError(ssl.SSLError(
            1, "[SSL: CERTIFICATE_VERIFY_FAILED] unable to get local "
               "issuer certificate"))
        self.assertIn("not trusted", certificates.check_connection(SERVER))

    def test_install_keeps_files_only_after_a_good_check(self):
        addr = "https://new.example.com"
        _Recorder.status = 496
        result = certificates.install(addr, client_path=self.pki.client_p12(),
                                      trust_contained_ca=False)
        self.assertFalse(result.ok)
        self.assertFalse(certificates.material_for(addr))
        self.assertEqual(os.listdir(os.path.join(
            certificates.certs_root(), certificates.STAGING_DIRNAME)), [])
        _Recorder.status = 200
        result = certificates.install(addr, client_path=self.pki.client_p12(),
                                      trust_contained_ca=False)
        self.assertTrue(result.ok, result.message)
        self.assertTrue(certificates.material_for(addr).client_cert)

    def test_install_asks_for_a_password(self):
        p12 = self.pki.client_p12("pw", "locked.p12")
        result = certificates.install("https://n.example.com",
                                      client_path=p12)
        self.assertTrue(result.needs_password)
        self.assertEqual((result.password_for, result.file_name,
                          result.wrong_password),
                         ("client", "locked.p12", False))
        self.assertIn("locked.p12", result.message)
        result = certificates.install("https://n.example.com",
                                      client_path=p12, client_password="no")
        self.assertTrue(result.needs_password and result.wrong_password)
        result = certificates.install("https://n.example.com",
                                      client_path=p12, client_password="pw",
                                      trust_contained_ca=True)
        self.assertTrue(result.ok, result.message)

    def test_one_password_opens_a_protected_ca_bundle_too(self):
        p12 = self.pki.client_p12("pw", "both.p12")
        result = certificates.install("https://n2.example.com",
                                      ca_path=p12, client_path=p12,
                                      password="pw")
        self.assertTrue(result.ok, result.message)
        m = certificates.material_for("https://n2.example.com")
        self.assertTrue(m.ca_file and m.client_cert)

    def test_pasted_paths_are_cleaned(self):
        path = self.pki.ca_pem()
        result = certificates.install("https://q.example.com",
                                      ca_path='  "%s"  ' % path)
        self.assertTrue(result.ok, result.message)

    def test_nothing_given(self):
        result = certificates.install(SERVER, ca_path="  ", client_path="")
        self.assertFalse(result.ok)
        self.assertTrue(result.message)


class _NoNetwork(CertsCase):
    """The connection check answers 200 without a network."""

    def setUp(self):
        super().setUp()
        _Recorder.sent = []
        _Recorder.status, _Recorder.body, _Recorder.error = 200, b"", None
        p = mock.patch.object(requests.adapters.HTTPAdapter, "send",
                              _Recorder.send)
        p.start()
        self.addCleanup(p.stop)


class OneFileTest(_NoNetwork):
    """A CA and a client certificate in one file, as a .p12 or a PEM
    bundle usually is: whatever field it is picked in, the other half is
    offered, not taken silently."""

    ADDR = "https://one.example.com"

    def custom_cas(self):
        from cryptography import x509
        path = os.path.join(certificates.server_dir(self.ADDR),
                            certificates.CUSTOM_CA_FILE)
        if not os.path.exists(path):
            return []
        with open(path, "rb") as fh:
            return [c.subject.rfc4514_string() for c in
                    x509.load_pem_x509_certificates(fh.read())]

    def test_a_client_file_offers_its_ca(self):
        p12 = self.pki.client_p12()
        result = certificates.install(self.ADDR, client_path=p12)
        self.assertFalse(result.ok)
        self.assertEqual(result.question, certificates.TRUST_CONTAINED_CA)
        self.assertEqual(result.subjects, ["Test CA"])
        self.assertEqual(result.file_name, "client.p12")
        self.assertFalse(certificates.material_for(self.ADDR))

        result = certificates.install(self.ADDR, client_path=p12,
                                      trust_contained_ca=True)
        self.assertTrue(result.ok, result.message)
        m = certificates.material_for(self.ADDR)
        self.assertTrue(m.client_cert and m.ca_file)
        self.assertEqual(self.custom_cas(), ["CN=Test CA"])

    def test_not_trusting_it_keeps_only_the_client_certificate(self):
        result = certificates.install(self.ADDR,
                                      client_path=self.pki.client_p12(),
                                      trust_contained_ca=False)
        self.assertTrue(result.ok, result.message)
        m = certificates.material_for(self.ADDR)
        self.assertTrue(m.client_cert)
        self.assertIsNone(m.ca_file)

    def test_an_already_trusted_ca_is_not_asked_about(self):
        self.assertTrue(certificates.install(
            self.ADDR, ca_path=self.pki.ca_pem()).ok)
        result = certificates.install(self.ADDR,
                                      client_path=self.pki.client_p12())
        self.assertTrue(result.ok, result.message)
        self.assertEqual(self.custom_cas(), ["CN=Test CA"])

    def test_a_ca_file_offers_its_client_certificate(self):
        p12 = self.pki.client_p12("pw", "bundle.p12")
        result = certificates.install(self.ADDR, ca_path=p12,
                                      ca_password="pw")
        self.assertEqual(result.question, certificates.USE_CONTAINED_CLIENT)
        self.assertEqual(result.subjects, ["client"])

        result = certificates.install(self.ADDR, ca_path=p12,
                                      ca_password="pw",
                                      use_contained_client=True)
        self.assertTrue(result.ok, result.message)
        self.assertTrue(certificates.material_for(self.ADDR).client_cert)
        self.assertEqual(self.custom_cas(), ["CN=Test CA"])

    def test_declined_the_client_certificate_is_not_trusted_as_a_ca(self):
        result = certificates.install(self.ADDR,
                                      ca_path=self.pki.client_p12(),
                                      use_contained_client=False)
        self.assertTrue(result.ok, result.message)
        self.assertFalse(certificates.material_for(self.ADDR).client_cert)
        # The .p12's own client certificate is never a trusted CA.
        self.assertEqual(self.custom_cas(), ["CN=Test CA"])

    def test_the_same_file_in_both_fields_means_both(self):
        p12 = self.pki.client_p12("pw", "both.p12")
        result = certificates.install(self.ADDR, ca_path=p12,
                                      client_path=' "%s" ' % p12,
                                      password="pw")
        self.assertTrue(result.ok, result.message)
        m = certificates.material_for(self.ADDR)
        self.assertTrue(m.client_cert and m.ca_file)
        self.assertEqual(self.custom_cas(), ["CN=Test CA"])

    def test_a_pem_bundle_works_like_a_p12(self):
        bundle = self.pki.path("bundle.pem", (
            self.pki.ca.public_bytes(serialization.Encoding.PEM)
            + self.pki.cert.public_bytes(serialization.Encoding.PEM)
            + self.pki.key_pem()))
        result = certificates.install(self.ADDR, client_path=bundle)
        self.assertEqual(result.question, certificates.TRUST_CONTAINED_CA)
        result = certificates.install(self.ADDR, ca_path=bundle)
        self.assertEqual(result.question, certificates.USE_CONTAINED_CLIENT)

    def test_a_key_for_another_certificate_is_refused(self):
        _k, other = _make_cert("someone else", self.pki.ca_key,
                               self.pki.ca.subject,
                               eku=[ExtendedKeyUsageOID.CLIENT_AUTH])
        path = self.pki.path("mixed.pem", other.public_bytes(
            serialization.Encoding.PEM) + self.pki.key_pem())
        result = certificates.install(self.ADDR, client_path=path)
        self.assertFalse(result.ok)
        self.assertIn("does not belong", result.message)


class PasswordPerFileTest(_NoNetwork):
    ADDR = "https://pw.example.com"

    def test_each_file_is_asked_for_by_name(self):
        ca = self.pki.client_p12("capw", "ca-bundle.p12")
        client = self.pki.client_p12("clientpw", "me.p12")
        result = certificates.install(self.ADDR, ca_path=ca,
                                      client_path=client)
        self.assertEqual((result.password_for, result.file_name),
                         ("client", "me.p12"))
        result = certificates.install(self.ADDR, ca_path=ca,
                                      client_path=client,
                                      client_password="clientpw")
        self.assertEqual((result.password_for, result.file_name,
                          result.wrong_password),
                         ("ca", "ca-bundle.p12", False))
        result = certificates.install(self.ADDR, ca_path=ca,
                                      client_path=client,
                                      client_password="clientpw",
                                      ca_password="capw")
        self.assertTrue(result.ok, result.message)

    def test_the_other_files_password_is_tried_first(self):
        ca = self.pki.client_p12("same", "ca-bundle.p12")
        client = self.pki.client_p12("same", "me.p12")
        result = certificates.install(self.ADDR, ca_path=ca,
                                      client_path=client,
                                      client_password="same")
        self.assertTrue(result.ok, result.message)

    def test_load_ca_of_a_p12_is_only_its_cas(self):
        certs = certificates.load_ca(self.pki.client_p12())
        self.assertEqual([c.subject.rfc4514_string() for c in certs],
                         ["CN=Test CA"])


class FakeHttp:
    def __init__(self):
        self.session = None
        self.started = 0

    def start_session(self):
        self.started += 1
        self.session = requests.Session()
        self.session.cert = ("leak.crt", "leak.key")


class FakeClient:
    def __init__(self):
        self.config = mock.Mock()
        self.config.data = {"http.max_retries": 3}
        self.http = FakeHttp()
        self.auth = mock.Mock()
        self.auth.session = None


class ApplyToClientTest(CertsCase):
    def test_client_sessions_and_websocket_keys(self):
        m = self.install()
        client = FakeClient()
        certificates.apply_to_client(client, SERVER)
        data = client.config.data
        self.assertEqual(data["auth.tls_server_ca"], m.ca_file)
        self.assertEqual(data["auth.tls_client_cert"], m.cert_file)
        self.assertTrue(data["auth.ssl"])
        self.assertIsInstance(client.auth.session.get_adapter(SERVER + "/"),
                              certificates.ServerAdapter)
        self.assertIsInstance(client.auth.session.get_adapter(OTHER + "/"),
                              certificates.OtherHostAdapter)
        client.http.start_session()
        self.assertIsNone(client.http.session.cert)
        self.assertIsInstance(client.http.session.get_adapter(SERVER + "/"),
                              certificates.ServerAdapter)
        # Applying twice does not wrap twice.
        certificates.apply_to_client(client, SERVER)
        client.http.start_session()
        self.assertEqual(client.http.started, 2)

    def test_no_material_clears_the_keys(self):
        client = FakeClient()
        client.config.data["auth.tls_client_cert"] = "old"
        client.config.data["auth.tls_client_key"] = "old"
        certificates.apply_to_client(client, SERVER)
        self.assertNotIn("auth.tls_client_cert", client.config.data)
        self.assertIsNone(client.config.data["auth.tls_server_ca"])

    def test_test_doubles_are_left_alone(self):
        certificates.apply_to_client(object(), SERVER)


class ErrorTextTest(unittest.TestCase):
    def _ssl(self, text):
        inner = ssl.SSLError(1, text)
        outer = requests.exceptions.SSLError(inner)
        return requests.exceptions.ConnectionError(outer)

    def test_messages(self):
        cases = {
            "[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed: "
            "unable to get local issuer certificate": "not trusted",
            "[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed: "
            "certificate has expired": "expired",
            "[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed: "
            "Hostname mismatch": "different address",
            "[SSL: TLSV13_ALERT_CERTIFICATE_REQUIRED] tlsv13 alert "
            "certificate required": "requires a client certificate",
            "[SSL: TLSV1_ALERT_UNKNOWN_CA] tlsv1 alert unknown ca":
                "issuer",
            "[SSL: SSLV3_ALERT_HANDSHAKE_FAILURE] sslv3 alert handshake "
            "failure": "rejected",
        }
        for text, want in cases.items():
            with self.subTest(text=text):
                self.assertIn(want, certificates.describe_tls_error(
                    self._ssl(text)))

    def test_not_tls(self):
        self.assertIsNone(certificates.describe_tls_error(
            requests.exceptions.ConnectionError("Connection refused")))


class ResetHintTest(CertsCase):
    """TLS 1.3: a missing client certificate often shows up as a reset."""

    def _reset(self):
        return requests.exceptions.ConnectionError(
            ConnectionResetError(10054, "forcibly closed"))

    def test_reset_without_a_client_cert_hints_at_one(self):
        self.assertIn("may require a client certificate",
                      certificates.describe_tls_error(self._reset(), SERVER))

    def test_windows_abort_counts_too(self):
        # What a TLS 1.3 refusal looks like on Windows (seen live, 10053).
        exc = requests.exceptions.ConnectionError(ConnectionAbortedError(
            10053, "An established connection was aborted"))
        self.assertIn("may require a client certificate",
                      certificates.describe_tls_error(exc, SERVER))

    def test_with_a_client_cert_it_says_it_was_not_accepted(self):
        self.install()
        self.assertIn("may not accept this client certificate",
                      certificates.describe_tls_error(self._reset(), SERVER))

    def test_files_under_test_decide_not_the_saved_ones(self):
        staged = certificates.stage(SERVER, client_path=self.pki.client_p12())
        self.addCleanup(certificates.discard, staged)
        self.assertIn("may not accept", certificates.describe_tls_error(
            self._reset(), SERVER, staged.material))

    def test_no_hint_without_an_https_url(self):
        self.assertIsNone(certificates.describe_tls_error(self._reset()))
        self.assertIsNone(certificates.describe_tls_error(
            self._reset(), "http://jf.example.com"))

    def test_a_named_tls_failure_wins_over_the_hint(self):
        exc = requests.exceptions.SSLError(ssl.SSLError(
            1, "[SSL: CERTIFICATE_VERIFY_FAILED] self-signed certificate"))
        self.assertIn("not trusted",
                      certificates.describe_tls_error(exc, SERVER))


if __name__ == "__main__":
    unittest.main()
