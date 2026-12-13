"""Per-server TLS material: a custom CA and a client certificate (mTLS).

**The one rule of this module:** the material for a server is used only for
requests to that server -- same scheme, host and port. Every other host
(GitHub for the update check, a trailer on YouTube, a third-party image,
another Jellyfin server) gets the default verification and never sees the
client certificate. Every helper below is built around that, so callers
should go through them instead of passing ``cert=``/``verify=`` themselves.

Files live in ``<config dir>/certs/<scheme>_<host>_<port>/``:

- ``ca.custom.pem`` -- the custom CA certificates exactly as imported.
- ``ca.pem`` -- the bundle that is actually used: the custom CA plus the
  certifi roots, so a server that later moves to a public certificate still
  works. ``requests`` and mpv both *replace* their default store with the
  file they are given, which is why the bundle has to carry both.
- ``client.crt.pem`` -- the client certificate and its chain.
- ``client.key.pem`` -- its private key, unencrypted, owner-only. mpv and
  FFmpeg cannot take a passphrase, so this is the price of playback.

New files are written to a staging directory first and only moved into place
after a connection check with them has passed (see :func:`stage`).

The legacy global settings ``tls_client_cert``, ``tls_client_key`` and
``tls_server_ca`` still work: they are the default for a *Jellyfin server*
that has no files of its own, and are never applied to any other host.
"""

import datetime
import logging
import os
import shutil
import ssl
import sys
import threading
import uuid
from collections.abc import MutableMapping
from dataclasses import dataclass, field
from typing import Optional

import requests
from requests.adapters import HTTPAdapter

from . import conffile
from .conf import settings
from .constants import APP_NAME
from .i18n import _
from .utils import url_origin

log = logging.getLogger("certificates")

CERTS_DIRNAME = "certs"
STAGING_DIRNAME = ".staging"
CUSTOM_CA_FILE = "ca.custom.pem"
CA_FILE = "ca.pem"
CERT_FILE = "client.crt.pem"
KEY_FILE = "client.key.pem"

#: Schemes that carry TLS. ``wss`` is the websocket of an ``https`` server and
#: shares its material.
_TLS_SCHEMES = {"https": "https", "wss": "https"}


class CertificateError(Exception):
    """A certificate file could not be used. The message is for the user."""


def available():
    """Whether certificate files can be read here. Reading them needs the
    optional ``cryptography`` package (``jellyfin-mpv-shim[certificates]``);
    files already kept are plain PEM and keep working without it."""
    try:
        import cryptography  # noqa: F401
    except ImportError:
        return False
    return True


def _need_cryptography():
    if not available():
        raise CertificateError(_(
            'Reading certificate files needs the Python package '
            '"cryptography". Install it, then try again.'))


class PasswordRequired(CertificateError):
    """The file is encrypted and no password, or the wrong one, was given."""

    def __init__(self, message, wrong_password=False):
        super().__init__(message)
        self.wrong_password = wrong_password


@dataclass(frozen=True)
class TlsMaterial:
    """Paths to the PEM files for one server. Any of them may be missing."""

    ca_file: Optional[str] = None
    cert_file: Optional[str] = None
    key_file: Optional[str] = None

    @property
    def client_cert(self):
        """``(cert, key)`` for requests, or None without a complete pair."""
        if self.cert_file and self.key_file:
            return (self.cert_file, self.key_file)
        return None

    def __bool__(self):
        return bool(self.ca_file or self.client_cert)


# ---- Origins and paths ---------------------------------------------------

def tls_origin(url):
    """``(scheme, host, port)`` of a TLS URL, with ``wss`` folded into
    ``https``, or None for plain http and anything unparseable."""
    origin = url_origin(url) if url else None
    if origin is None:
        return None
    scheme = _TLS_SCHEMES.get(origin[0])
    if scheme is None:
        return None
    port = origin[2] or 443
    return (scheme, origin[1].lower(), port)


def _dir_name(origin):
    scheme, host, port = origin
    safe = "".join(c if c.isalnum() or c in ".-" else "_" for c in host)
    return "%s_%s_%d" % (scheme, safe, port)


def certs_root():
    return os.path.join(conffile.confdir(APP_NAME), CERTS_DIRNAME)


def server_dir(address):
    """The directory that holds ``address``'s files, or None for a non-TLS
    address. It may not exist."""
    origin = tls_origin(address)
    if origin is None:
        return None
    return os.path.join(certs_root(), _dir_name(origin))


def _material_in(directory):
    if not directory or not os.path.isdir(directory):
        return TlsMaterial()

    def present(name):
        path = os.path.join(directory, name)
        return path if os.path.isfile(path) else None

    cert, key = present(CERT_FILE), present(KEY_FILE)
    if not (cert and key):
        cert = key = None
    return TlsMaterial(present(CA_FILE), cert, key)


# ---- Which origins are Jellyfin servers ----------------------------------

_registered: "set[tuple[str, str, int]]" = set()
_registered_lock = threading.Lock()


def register_server(address):
    """Note that ``address`` is a Jellyfin server we talk to.

    Saved logins are found on their own (:func:`is_server_url`); this covers
    an address that is being added and has no saved login yet."""
    origin = tls_origin(address)
    if origin is not None:
        with _registered_lock:
            _registered.add(origin)


def _saved_server_origins():
    try:
        from .users import userManager
        servers = userManager.known_servers()
    except Exception:
        log.debug("could not list saved servers", exc_info=True)
        return set()
    return {o for o in (tls_origin(s.get("address")) for s in servers) if o}


def is_server_url(url):
    """Whether ``url`` is on the origin of a Jellyfin server we use."""
    origin = tls_origin(url)
    if origin is None:
        return False
    with _registered_lock:
        if origin in _registered:
            return True
    if os.path.isdir(os.path.join(certs_root(), _dir_name(origin))):
        return True
    return origin in _saved_server_origins()


def _legacy_material():
    cert, key = settings.tls_client_cert, settings.tls_client_key
    if not (cert and key):
        cert = key = None
    return TlsMaterial(settings.tls_server_ca or None, cert, key)


def material_for(url):
    """The material to use for ``url``, or an empty one.

    Empty unless ``url`` is on a Jellyfin server's own origin. A server with
    its own files uses only those; otherwise the legacy global settings."""
    origin = tls_origin(url)
    if origin is None:
        return TlsMaterial()
    own = _material_in(os.path.join(certs_root(), _dir_name(origin)))
    if own:
        return own
    if is_server_url(url):
        return _legacy_material()
    return TlsMaterial()


def _is_our_ca(path):
    """Whether ``path`` is a CA file this module manages or the legacy one.
    Used to keep those CAs from verifying any other host."""
    if not isinstance(path, str):
        return False
    try:
        full = os.path.normcase(os.path.abspath(path))
        root = os.path.normcase(os.path.abspath(certs_root()))
        if full.startswith(root + os.sep):
            return True
        legacy = settings.tls_server_ca
        return bool(legacy) and full == os.path.normcase(
            os.path.abspath(legacy))
    except Exception:
        return False


# ---- requests ------------------------------------------------------------

def _verify_value(material, fallback=True):
    if settings.ignore_ssl_cert:
        return False
    if material.ca_file:
        return material.ca_file
    if _is_our_ca(fallback):
        return True
    return fallback


class ServerAdapter(HTTPAdapter):
    """Adapter mounted on one Jellyfin server's origin only.

    It decides ``verify`` and ``cert`` itself, whatever the request asked
    for, so the server always gets its own material.

    Given an ``address`` it looks the files up on every request (a few
    ``stat`` calls), so certificates added, renewed or removed in the
    dialog apply to sessions that already exist. Given ``material`` it
    uses exactly that -- staged files under test."""

    def __init__(self, material=None, address=None, **kwargs):
        self._fixed = material
        self._address = address
        super().__init__(**kwargs)

    @property
    def material(self):
        if self._fixed is not None:
            return self._fixed
        return material_for(self._address)

    def send(self, request, **kwargs):
        material = self.material
        kwargs["verify"] = _verify_value(material,
                                         kwargs.get("verify", True))
        kwargs["cert"] = material.client_cert
        return super().send(request, **kwargs)


class OtherHostAdapter(HTTPAdapter):
    """Adapter for every other https host on a session that talks to a
    server: never a client certificate, never our CA.

    This is what keeps a redirect from the server to another host from
    taking the certificate with it."""

    def send(self, request, **kwargs):
        kwargs["cert"] = None
        if _is_our_ca(kwargs.get("verify")):
            kwargs["verify"] = True
        return super().send(request, **kwargs)


def _prefixes(origin):
    scheme, host, port = origin
    shown = "[%s]" % host if ":" in host else host
    prefixes = ["%s://%s:%d/" % (scheme, shown, port)]
    if port == 443:
        prefixes.append("%s://%s/" % (scheme, shown))
    return prefixes


def secure_session(session, address, material=None, **adapter_kwargs):
    """Set up ``session`` so ``address``'s origin gets its material and
    every other https host gets none.

    ``material`` overrides the stored files -- used while staged files are
    being checked. ``adapter_kwargs`` go to both adapters (pool sizes,
    ``max_retries``). Safe to call again; it just remounts."""
    session.cert = None
    if _is_our_ca(session.verify):
        session.verify = True
    session.mount("https://", OtherHostAdapter(**adapter_kwargs))
    origin = tls_origin(address)
    if origin is None:
        return session
    adapter = ServerAdapter(material, address, **adapter_kwargs)
    for prefix in _prefixes(origin):
        session.mount(prefix, adapter)
    return session


def servers_session(addresses, **adapter_kwargs):
    """A new session for several servers at once: each server's origin gets
    its own material, every other https host gets none.

    For a long-lived session shared by worker threads (the thumbnail
    store): build a new one when the server list changes instead of
    remounting adapters under running requests."""
    session = requests.Session()
    session.mount("https://", OtherHostAdapter(**adapter_kwargs))
    session.mount("http://", HTTPAdapter(**adapter_kwargs))
    for address in addresses:
        origin = tls_origin(address)
        if origin is None:
            continue
        adapter = ServerAdapter(None, address, **adapter_kwargs)
        for prefix in _prefixes(origin):
            session.mount(prefix, adapter)
    return session


def get(url, **kwargs):
    """``requests.get`` with this module's rule applied. Callers should not
    pass ``verify``/``cert``.

    With material for ``url``, a fresh session per call (like
    ``requests.get`` itself, so streaming works the same) whose adapters
    keep the certificate on the server's origin even across a redirect.
    Without, the plain ``requests.get`` -- unchanged behaviour, with
    ``ignore_ssl_cert`` applied for a server URL only."""
    material = material_for(url)
    if not material:
        if settings.ignore_ssl_cert and is_server_url(url):
            kwargs.setdefault("verify", False)
        return requests.get(url, **kwargs)
    with requests.Session() as session:
        secure_session(session, url, material)
        return session.get(url, **kwargs)


def apply_to_client(client, address, material=None):
    """Give a ``JellyfinClient`` the material for ``address``.

    - The connection manager's session (connect, login, Quick Connect) and
      the HTTP session (everything after) get :func:`secure_session`.
    - The websocket reads the ``auth.tls_*`` keys. It only ever connects to
      the server itself, so it may have them.
    - The apiclient also puts those keys on the whole HTTP session and on
      every request's ``verify``; the session is fixed up after it starts,
      and :class:`OtherHostAdapter` drops our CA from other hosts.

    Tolerates test doubles that are not real clients."""
    config = getattr(client, "config", None)
    data = getattr(config, "data", None)
    if not isinstance(data, MutableMapping):
        return
    register_server(address)
    # The websocket reads these keys once per connect, so they are a
    # snapshot. The HTTP adapters below get ``material`` as given: None
    # means "look the files up per request", so later changes apply.
    current = material if material is not None else material_for(address)

    data["auth.ssl"] = not settings.ignore_ssl_cert
    data["auth.tls_server_ca"] = current.ca_file
    if current.client_cert:
        data["auth.tls_client_cert"] = current.cert_file
        data["auth.tls_client_key"] = current.key_file
    else:
        data.pop("auth.tls_client_cert", None)
        data.pop("auth.tls_client_key", None)

    retries = data.get("http.max_retries")
    adapter_kwargs = {"max_retries": retries} if retries is not None else {}

    auth = getattr(client, "auth", None)
    if auth is not None and hasattr(auth, "session"):
        auth.session = secure_session(requests.Session(), address, material,
                                      **adapter_kwargs)

    http = getattr(client, "http", None)
    start = getattr(http, "start_session", None)
    if start is None or getattr(start, "_tls_wrapped", False):
        return

    def start_session():
        start()
        if http.session is not None:
            secure_session(http.session, address, material, **adapter_kwargs)

    start_session._tls_wrapped = True
    http.start_session = start_session
    if getattr(http, "session", None) is not None:
        secure_session(http.session, address, material, **adapter_kwargs)


# ---- mpv -----------------------------------------------------------------

#: The mpv properties this module sets. Kept together so the player can
#: restore all of them for a URL that is not a server's.
MPV_PROPERTIES = ("tls-ca-file", "tls-cert-file", "tls-key-file",
                  "tls-verify")


def mpv_properties(url):
    """mpv properties to set before loading ``url``.

    An empty dict means "not a server URL with material": the player then
    puts mpv's own values back."""
    material = material_for(url)
    if not material:
        return {}
    props = {}
    if material.ca_file:
        props["tls-ca-file"] = material.ca_file
        # mpv does not verify by default; a CA was given to be checked.
        props["tls-verify"] = not settings.ignore_ssl_cert
    if material.client_cert:
        props["tls-cert-file"] = material.cert_file
        props["tls-key-file"] = material.key_file
    return props


# ---- Reading certificate files -------------------------------------------

def _read(path):
    try:
        with open(path, "rb") as fh:
            return fh.read()
    except OSError as e:
        raise CertificateError(
            _("Could not read the file: %s") % e.strerror) from e


def _password_bytes(password):
    if password is None or password == "":
        return None
    return password.encode("utf-8") if isinstance(password, str) else password


def _is_pem(data):
    return b"-----BEGIN" in data


def _load_pkcs12(data, password):
    from cryptography.hazmat.primitives.serialization import pkcs12
    try:
        return pkcs12.load_key_and_certificates(data,
                                                _password_bytes(password))
    except ValueError as e:
        # One error for both "no password" and "wrong password"; tell the
        # two apart by whether one was given.
        if password:
            raise PasswordRequired(_("Wrong password for the certificate."),
                                   wrong_password=True) from e
        raise PasswordRequired(
            _("The certificate is protected by a password.")) from e


@dataclass
class FileContents:
    """What one certificate file holds. ``cert`` is the certificate that
    belongs to ``key`` (None without a key), ``chain`` the other
    certificates, in file order."""

    key: object
    cert: object
    chain: list
    pkcs12: bool

    @property
    def certs(self):
        return ([self.cert] if self.cert is not None else []) + self.chain

    def cas(self):
        """The CA certificates in the file that are valid now, without the
        key's own certificate: in a .p12 or a PEM bundle these are usually
        the CA that issued the client certificate."""
        seen, found = set(), []
        for c in self.chain:
            fp = _fingerprint(c)
            if fp not in seen and _is_ca(c) and _valid_now(c):
                seen.add(fp)
                found.append(c)
        return found


def _fingerprint(cert):
    from cryptography.hazmat.primitives import hashes
    return cert.fingerprint(hashes.SHA256())


def _is_ca(cert):
    from cryptography import x509
    try:
        return cert.extensions.get_extension_for_class(
            x509.BasicConstraints).value.ca
    except x509.ExtensionNotFound:
        return False


def _valid_now(cert):
    now = datetime.datetime.now(datetime.timezone.utc)
    return cert.not_valid_before_utc <= now <= cert.not_valid_after_utc


def _load_pem_key(key_data, password):
    from cryptography.hazmat.primitives import serialization
    try:
        return serialization.load_pem_private_key(
            key_data, _password_bytes(password))
    except TypeError as e:
        # Raised for an encrypted key without a password, and for a
        # password given to a key that has none.
        if password:
            raise CertificateError(
                _("The private key is not protected by a password.")) from e
        raise PasswordRequired(
            _("The private key is protected by a password.")) from e
    except ValueError as e:
        if password:
            raise PasswordRequired(_("Wrong password for the private key."),
                                   wrong_password=True) from e
        raise CertificateError(
            _("The private key could not be read.")) from e


def read_file(path, password=None):
    """Everything in a certificate file: PEM (certificates and maybe a
    key), DER, or PKCS#12. One file can hold
    a CA and a client certificate together; :class:`FileContents` keeps
    them apart.

    Raises :class:`CertificateError` / :class:`PasswordRequired`."""
    _need_cryptography()
    from cryptography import x509
    data = _read(path)
    if _is_pem(data):
        certs = []
        if b"CERTIFICATE-----" in data:
            try:
                certs = x509.load_pem_x509_certificates(data)
            except ValueError as e:
                raise CertificateError(
                    _("The file has no valid certificate.")) from e
        key = None
        if b"PRIVATE KEY-----" in data:
            key = _load_pem_key(data, password)
        if not certs:
            raise CertificateError(_("The file has no valid certificate."))
        cert = None
        if key is not None:
            mine = _public_der(key.public_key())
            cert = next((c for c in certs
                         if _public_der(c.public_key()) == mine), None)
            if cert is None:
                raise CertificateError(_("The private key does not belong "
                                         "to the certificate."))
        chain = [c for c in certs if c is not cert]
        return FileContents(key, cert, chain, pkcs12=False)
    try:
        return FileContents(None, None, [x509.load_der_x509_certificate(data)],
                            pkcs12=False)
    except ValueError:
        pass
    key, cert, extra = _load_pkcs12(data, password)
    extra = list(extra or [])
    if key is None:
        # A certificates-only .p12: all of them are "chain".
        return FileContents(None, None, ([cert] if cert else []) + extra,
                            pkcs12=True)
    return FileContents(key, cert, extra, pkcs12=True)


def ca_certificates(contents):
    """The certificates to trust from a file picked as CA certificate.

    A PEM or DER file without a key is taken whole: a server's own
    self-signed certificate is a fine thing to trust there. From a .p12,
    or a file that also holds a key, only the CA certificates are taken --
    never the client certificate itself."""
    if contents.key is None and not contents.pkcs12:
        return list(contents.chain)
    return contents.cas()


def load_ca(path, password=None):
    """The CA certificates in ``path``: PEM (one or more), DER or PKCS#12."""
    certs = ca_certificates(read_file(path, password))
    if not certs:
        raise CertificateError(_("This file contains no CA certificate."))
    return certs


def load_client(path, password=None):
    """``(key, cert, chain)`` from one file: PKCS#12, or PEM holding the
    certificate and its key."""
    contents = read_file(path, password)
    _require_key(contents)
    check_client(contents.key, contents.cert)
    return contents.key, contents.cert, contents.chain


def _require_key(contents):
    if contents.key is None:
        raise CertificateError(
            _("The file must hold both a certificate and its private key."))


def _public_der(public_key):
    from cryptography.hazmat.primitives import serialization
    return public_key.public_bytes(
        serialization.Encoding.DER,
        serialization.PublicFormat.SubjectPublicKeyInfo)


def check_client(key, cert):
    """Refuse a key that does not belong to the certificate, or a
    certificate that may not be used to log in to a server."""
    from cryptography import x509
    from cryptography.x509.oid import ExtendedKeyUsageOID
    if _public_der(key.public_key()) != _public_der(cert.public_key()):
        raise CertificateError(
            _("The private key does not belong to the certificate."))
    try:
        usage = cert.extensions.get_extension_for_class(
            x509.ExtendedKeyUsage).value
    except x509.ExtensionNotFound:
        return
    if ExtendedKeyUsageOID.CLIENT_AUTH not in usage:
        raise CertificateError(
            _("The certificate may not be used as a client certificate."))


def _cert_pem(certs):
    from cryptography.hazmat.primitives import serialization
    return b"".join(c.public_bytes(serialization.Encoding.PEM)
                    for c in certs)


def _key_pem(key):
    from cryptography.hazmat.primitives import serialization
    return key.private_bytes(serialization.Encoding.PEM,
                             serialization.PrivateFormat.PKCS8,
                             serialization.NoEncryption())


def _certifi_pem():
    try:
        import certifi
        with open(certifi.where(), "rb") as fh:
            return fh.read()
    except Exception:
        log.warning("certifi roots not found; the CA bundle will hold only "
                    "the custom CA", exc_info=True)
        return b""


# ---- Storing -------------------------------------------------------------

def _make_private_dir(path):
    os.makedirs(path, exist_ok=True)
    if sys.platform != "win32":
        os.chmod(path, 0o700)


def _write_private(path, data):
    """Write ``data`` readable by the owner only. On Windows the profile
    directory's own permissions already limit it to the user."""
    tmp = path + ".tmp"
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_BINARY", 0)
    fd = os.open(tmp, flags, 0o600)
    with os.fdopen(fd, "wb") as fh:
        fh.write(data)
    os.replace(tmp, path)


@dataclass
class Staged:
    """Files written for ``address`` that are not in use yet."""

    address: str
    directory: str
    material: TlsMaterial


def stage(address, ca_path=None, client_path=None, password=None,
          ca_password=None, keep_existing=True,
          ca_certs=None, client=None):
    """Read and check the given files and write them to a staging
    directory. Nothing in use changes until :func:`commit`.

    ``ca_certs`` (certificates) and ``client`` (``(key, cert, chain)``)
    are already-read alternatives to ``ca_path`` and ``client_path``.

    With ``keep_existing``, a part that is not given (the CA, or the client
    certificate) is copied from the server's current files, so replacing
    one does not drop the other.

    Raises :class:`CertificateError` / :class:`PasswordRequired`."""
    if tls_origin(address) is None:
        raise CertificateError(
            _("Certificates can only be used with an https address."))
    staging = os.path.join(certs_root(), STAGING_DIRNAME, uuid.uuid4().hex)
    _make_private_dir(staging)
    try:
        current = server_dir(address)
        if ca_path:
            ca_certs = load_ca(ca_path, ca_password)
        if ca_certs:
            custom = _cert_pem(ca_certs)
            _write_private(os.path.join(staging, CUSTOM_CA_FILE), custom)
            _write_private(os.path.join(staging, CA_FILE),
                           custom + b"\n" + _certifi_pem())
        elif keep_existing:
            for name in (CUSTOM_CA_FILE, CA_FILE):
                _copy_if_present(current, staging, name)
        if client_path:
            client = load_client(client_path, password)
        if client:
            key, cert, chain = client
            _write_private(os.path.join(staging, CERT_FILE),
                           _cert_pem([cert] + chain))
            _write_private(os.path.join(staging, KEY_FILE), _key_pem(key))
        elif keep_existing:
            for name in (CERT_FILE, KEY_FILE):
                _copy_if_present(current, staging, name)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    return Staged(address, staging, _material_in(staging))


def _copy_if_present(src_dir, dst_dir, name):
    if not src_dir:
        return
    src = os.path.join(src_dir, name)
    if os.path.isfile(src):
        with open(src, "rb") as fh:
            _write_private(os.path.join(dst_dir, name), fh.read())


def commit(staged):
    """Put staged files in use for their server, replacing what was there."""
    target = server_dir(staged.address)
    old = target + ".old-" + uuid.uuid4().hex
    if os.path.isdir(target):
        os.replace(target, old)
    try:
        os.replace(staged.directory, target)
    except BaseException:
        if os.path.isdir(old):
            os.replace(old, target)
        raise
    shutil.rmtree(old, ignore_errors=True)
    if sys.platform != "win32":
        os.chmod(target, 0o700)
    return _material_in(target)


def discard(staged):
    shutil.rmtree(staged.directory, ignore_errors=True)


def remove(address, ca=True, client=True):
    """Stop using a server's CA and/or client certificate."""
    directory = server_dir(address)
    if not directory or not os.path.isdir(directory):
        return
    names = ((CUSTOM_CA_FILE, CA_FILE) if ca else ()) + \
        ((CERT_FILE, KEY_FILE) if client else ())
    for name in names:
        try:
            os.remove(os.path.join(directory, name))
        except FileNotFoundError:
            pass
    if not os.listdir(directory):
        os.rmdir(directory)


#: Body text nginx sends with its 400 for a missing or bad client
#: certificate; its own 495/496 status codes are not always passed on.
_NGINX_NO_CERT = b"No required SSL certificate was sent"
_NGINX_BAD_CERT = b"The SSL certificate error"


def check_connection(address, material=None, timeout=10):
    """Whether ``address`` can be reached with ``material`` (default: what
    is in use for it). None when it can, else a message for the user.

    Any HTTP answer from Jellyfin counts: the question is only whether TLS
    gets through, not whether the user is signed in."""
    url = address.rstrip("/") + "/System/Info/Public"
    try:
        with requests.Session() as session:
            secure_session(session, address, material)
            resp = session.get(url, timeout=timeout)
            body = resp.content[:4096]
    except Exception as e:
        return (describe_tls_error(e, address, material)
                or _("Could not connect to the server."))
    if resp.status_code == 496 or _NGINX_NO_CERT in body:
        return _("The server requires a client certificate.")
    if resp.status_code == 495 or _NGINX_BAD_CERT in body:
        return _("The server rejected the client certificate.")
    return None


def _clean_path(path):
    """A path as typed or pasted: no surrounding quotes (Windows "Copy as
    path" adds them), ``~`` and variables expanded. Empty becomes None."""
    if not path:
        return None
    path = path.strip().strip('"').strip("'").strip()
    if not path:
        return None
    return os.path.expandvars(os.path.expanduser(path))


#: Questions :func:`install` can come back with, see InstallResult.
TRUST_CONTAINED_CA = "trust_contained_ca"
USE_CONTAINED_CLIENT = "use_contained_client"


@dataclass
class InstallResult:
    ok: bool
    message: Optional[str] = None
    #: A file is encrypted: ask for its password and try again, passing it
    #: as ``ca_password`` or ``client_password`` (``password_for``).
    needs_password: bool = False
    password_for: Optional[str] = None
    #: The password given for that file was wrong (not just missing).
    wrong_password: bool = False
    #: Name of the file a password or a question is about.
    file_name: Optional[str] = None
    #: A file holds more than the field it was picked in: ask, then try
    #: again with ``trust_contained_ca`` / ``use_contained_client`` set.
    question: Optional[str] = None
    #: The subjects (common names) the question is about.
    subjects: list = field(default_factory=list)


def _common_name(cert):
    from cryptography.x509.oid import NameOID
    names = cert.subject.get_attributes_for_oid(NameOID.COMMON_NAME)
    return names[0].value if names else cert.subject.rfc4514_string()


def _same_file(a, b):
    try:
        return os.path.samefile(a, b)
    except OSError:
        return os.path.normcase(os.path.abspath(a)) == \
            os.path.normcase(os.path.abspath(b))


class _NeedPassword(Exception):
    def __init__(self, which, path, wrong):
        super().__init__(which)
        self.result = InstallResult(
            False, needs_password=True, password_for=which,
            wrong_password=wrong, file_name=os.path.basename(path),
            message=(_("Wrong password for %s.") if wrong
                     else _("Enter the password for %s."))
            % os.path.basename(path))


def _read_either(which, path, own, other):
    """Read ``path`` with its own password, else with the one typed for
    the other file (most people have one bundle and one password).
    Raises _NeedPassword when neither opens it."""
    tries = [p for p in dict.fromkeys((own, other)) if p] or [None]
    for password in tries:
        try:
            return read_file(path, password)
        except PasswordRequired:
            continue
    raise _NeedPassword(which, path, wrong=bool(own))


def _untrusted_cas(contents, address):
    """``(trusted, new)``: the CAs kept for ``address``, and the CAs in
    ``contents`` that are not among them."""
    trusted = _current_cas(address)
    known = {_fingerprint(c) for c in trusted}
    return trusted, [c for c in contents.cas()
                     if _fingerprint(c) not in known]


def _usable_client(contents):
    """``(key, cert, chain)`` when ``contents`` holds a client certificate
    with its key that may be used to log in, else None."""
    if contents.key is None or contents.cert is None:
        return None
    try:
        check_client(contents.key, contents.cert)
    except CertificateError:
        return None
    return contents.key, contents.cert, contents.chain


def _ask(ok, question, path, subjects):
    return InstallResult(ok, question=question,
                         file_name=os.path.basename(path),
                         subjects=[_common_name(c) for c in subjects])


def open_file(which, path, password=None, address=None):
    """Read ``path`` as soon as it is picked for the ``which`` field ("ca"
    or "client"), so a password is asked for then and not at Save.

    Comes back as an :class:`InstallResult`: ``ok`` (the password, if one
    was given, opens it), ``needs_password`` (none given, or a wrong one),
    or ``message`` saying why the file cannot be used. Nothing is kept and
    the server is not asked; that is :func:`install`'s job.

    An ``ok`` file can also hold the other half, and then carries the
    question :func:`install` would ask about it at Save: TRUST_CONTAINED_CA
    for a client file with a CA not yet trusted for ``address``,
    USE_CONTAINED_CLIENT for a CA file with a client certificate and key."""
    path = _clean_path(path)
    name = os.path.basename(path or "")
    try:
        contents = read_file(path, password or None)
        if which == "client":
            _require_key(contents)
            check_client(contents.key, contents.cert)
    except PasswordRequired:
        return _NeedPassword(which, path, wrong=bool(password)).result
    except CertificateError as e:
        return InstallResult(False, str(e), file_name=name)
    if which == "client":
        _trusted, new = _untrusted_cas(contents, address)
        if new:
            return _ask(True, TRUST_CONTAINED_CA, path, new)
    elif _usable_client(contents):
        return _ask(True, USE_CONTAINED_CLIENT, path, [contents.cert])
    return InstallResult(True, file_name=name)


def _current_cas(address):
    """The custom CAs kept for ``address`` (none without cryptography)."""
    if not address or not available():
        return []
    from cryptography import x509
    directory = server_dir(address)
    try:
        with open(os.path.join(directory, CUSTOM_CA_FILE), "rb") as fh:
            return x509.load_pem_x509_certificates(fh.read())
    except (OSError, ValueError, TypeError):
        return []


def install(address, ca_path=None, client_path=None, password=None,
            check=True, ca_password=None,
            client_password=None, trust_contained_ca=None,
            use_contained_client=None):
    """Read the given files, check the server can be reached with them,
    and only then put them in use. The parts not given are kept.

    Each file has its own password (``password`` is the default for both);
    a missing or wrong one comes back as ``needs_password``, naming the
    file. One file can hold both a CA and a client certificate:

    * a client certificate file with a CA in it comes back with the
      question TRUST_CONTAINED_CA, unless that CA is trusted already. It
      is only needed when the same CA also issued the server's
      certificate, so it is not trusted without asking;
    * a CA file with a client certificate and key comes back with
      USE_CONTAINED_CLIENT, unless a client certificate file is given;
    * the same file in both fields means both, without asking.

    Answer by calling again with ``trust_contained_ca`` /
    ``use_contained_client`` set to True or False."""
    ca_path, client_path = _clean_path(ca_path), _clean_path(client_path)
    if not (ca_path or client_path):
        return InstallResult(False, _("Choose a CA certificate or a client "
                                      "certificate file."))
    ca_password = ca_password or password or None
    client_password = client_password or password or None
    one_file = bool(ca_path and client_path
                    and _same_file(ca_path, client_path))
    ca_certs, client = None, None
    try:
        if client_path:
            contents = _read_either("client", client_path, client_password,
                                    ca_password)
            _require_key(contents)
            check_client(contents.key, contents.cert)
            client = (contents.key, contents.cert, contents.chain)
            contained = contents.cas()
            if one_file:
                ca_certs = contained or None
                if ca_certs is None:
                    return InstallResult(False, _(
                        "This file contains no CA certificate."))
            elif contained and not ca_path:
                # A CA file given as well is the user's choice of CA; only
                # without one is the CA in this file worth asking about.
                trusted, new = _untrusted_cas(contents, address)
                if new:
                    if trust_contained_ca is None:
                        return _ask(False, TRUST_CONTAINED_CA, client_path,
                                    new)
                    if trust_contained_ca:
                        ca_certs = trusted + new
        if ca_path and not one_file:
            contents = _read_either("ca", ca_path, ca_password,
                                    client_password)
            ca_certs = ca_certificates(contents)
            contained = _usable_client(contents)
            if contained and not client_path:
                if use_contained_client is None:
                    return _ask(False, USE_CONTAINED_CLIENT, ca_path,
                                [contents.cert])
                if use_contained_client:
                    client = contained
            if not ca_certs:
                if client is None:
                    return InstallResult(False, _(
                        "This file contains no CA certificate."))
                ca_certs = None     # only its client certificate is used
        staged = stage(address, ca_certs=ca_certs, client=client)
    except _NeedPassword as e:
        return e.result
    except PasswordRequired as e:
        return InstallResult(False, str(e), needs_password=True)
    except CertificateError as e:
        return InstallResult(False, str(e))
    if check:
        problem = check_connection(address, staged.material)
        if problem:
            discard(staged)
            return InstallResult(False, problem)
    commit(staged)
    return InstallResult(True)


def summary(address):
    """What is installed for ``address``, for the settings screen:
    ``{"ca": [...], "client": {...} or None}`` with subject, issuer and
    expiry as text. Missing or unreadable parts are left out. Without
    the cryptography package the files kept are only named."""
    directory = server_dir(address)
    result = {"ca": [], "client": None}
    if not directory or not os.path.isdir(directory):
        return result
    if not available():
        if os.path.isfile(os.path.join(directory, CUSTOM_CA_FILE)):
            result["ca"] = [{"subject": CUSTOM_CA_FILE}]
        if os.path.isfile(os.path.join(directory, CERT_FILE)):
            result["client"] = {"subject": CERT_FILE}
        return result
    from cryptography import x509

    def describe(cert):
        return {"subject": cert.subject.rfc4514_string(),
                "issuer": cert.issuer.rfc4514_string(),
                "not_after": cert.not_valid_after_utc.isoformat()}

    try:
        with open(os.path.join(directory, CUSTOM_CA_FILE), "rb") as fh:
            result["ca"] = [describe(c) for c in
                            x509.load_pem_x509_certificates(fh.read())]
    except (OSError, ValueError):
        pass
    try:
        with open(os.path.join(directory, CERT_FILE), "rb") as fh:
            result["client"] = describe(
                x509.load_pem_x509_certificates(fh.read())[0])
    except (OSError, ValueError, IndexError):
        pass
    return result


# ---- Errors --------------------------------------------------------------

def _chain(exc):
    seen = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        yield exc
        for arg in getattr(exc, "args", ()):
            if isinstance(arg, BaseException):
                yield from _chain(arg)
            reason = getattr(arg, "reason", None)
            if isinstance(reason, BaseException):
                yield from _chain(reason)
        exc = exc.__cause__ or exc.__context__


def _dropped(e):
    """A connection the server closed instead of answering. Under TLS 1.3
    a server checks the client certificate after the handshake, so its
    refusal arrives like this rather than as a TLS alert: a reset on
    Linux, an abort (10053) on Windows, an EOF or a closed connection on
    others."""
    import http.client
    return (isinstance(e, (ConnectionResetError, ConnectionAbortedError,
                           ssl.SSLEOFError, http.client.RemoteDisconnected))
            or "EOF OCCURRED IN VIOLATION OF PROTOCOL" in str(e).upper())


def describe_tls_error(exc, url=None, material=None):
    """A message for the user if ``exc`` was caused by TLS, else None.

    With ``url`` (and ``material``, for files still being checked; else
    what is in use for ``url``): a connection the server dropped on an
    https address is reported as a client certificate problem -- missing
    when none was sent, not accepted when one was. See `_dropped`."""
    texts = []
    is_tls = False
    dropped = False
    for e in _chain(exc):
        if isinstance(e, (ssl.SSLError, requests.exceptions.SSLError)):
            is_tls = True
        if _dropped(e):
            dropped = True
        texts.append(str(e))
    upper = " ".join(texts).upper()
    specific = _specific_tls_message(upper)
    if specific:
        return specific
    if dropped and url and tls_origin(url) is not None:
        if material is None:
            material = material_for(url)
        if material.client_cert:
            return _("The server closed the connection. It may not accept "
                     "this client certificate.")
        return _("The server closed the connection. It may require a "
                 "client certificate.")
    if not is_tls and "SSL" not in upper and "CERTIFICATE" not in upper:
        return None
    if "CERTIFICATE_VERIFY_FAILED" in upper:
        return _("The server's certificate could not be verified.")
    return _("Secure connection failed: %s") % texts[0] if texts else None


def _specific_tls_message(upper):
    """The message for a TLS failure that names its cause, or None."""
    if "CERTIFICATE HAS EXPIRED" in upper:
        return _("The server's certificate has expired.")
    if "HOSTNAME MISMATCH" in upper or "DOESN'T MATCH" in upper:
        return _("The server's certificate is for a different address.")
    if ("UNABLE TO GET LOCAL ISSUER" in upper or "SELF-SIGNED" in upper
            or "SELF SIGNED" in upper):
        return _("The server's certificate is not trusted. Add the CA "
                 "certificate that signed it.")
    if "CERTIFICATE_REQUIRED" in upper or "CERTIFICATE REQUIRED" in upper:
        return _("The server requires a client certificate.")
    if "UNKNOWN_CA" in upper or "UNKNOWN CA" in upper:
        return _("The server did not accept the client certificate's "
                 "issuer.")
    if ("BAD_CERTIFICATE" in upper or "BAD CERTIFICATE" in upper
            or "CERTIFICATE_EXPIRED" in upper
            or "HANDSHAKE_FAILURE" in upper):
        return _("The server rejected the client certificate, or needs one.")
    return None
