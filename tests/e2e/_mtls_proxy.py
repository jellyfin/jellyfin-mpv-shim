"""A TLS proxy that requires a client certificate, in front of the QA server.

For tests of the per-server certificates (test_certificates_live): the app
signs in at ``proxy.address`` and the proxy passes the bytes through to
``JMS_E2E_SERVER``, but only for a client certificate signed by its own CA.

:func:`make_pki` writes a throwaway set of files to a directory:

* ``ca.crt``           -- the proxy's private CA (CN "E2E Test CA");
* ``client.p12``       -- a client certificate from that CA (CN "e2e-client")
  with the CA in it, password :data:`PASSWORD`;
* ``other-client.p12`` -- a client certificate from another CA, which the
  proxy refuses; same password;
* ``cert-only.pem``    -- client.p12's certificate without its key;
* ``server.pem``       -- the proxy's own certificate, for localhost.

:class:`Proxy` runs in a thread of the test process on a free port and keeps
``accepted`` (the client CN of each connection it let through) and
``refused`` (the TLS error of each it did not).
"""

import asyncio
import datetime
import ipaddress
import os
import ssl
import threading

PASSWORD = "clientpw"
CA_NAME = "E2E Test CA"
CLIENT_NAME = "e2e-client"


def _cert(cn, issuer_key=None, issuer=None, ca=False, eku=None, san=None):
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID
    key = ec.generate_private_key(ec.SECP256R1())
    now = datetime.datetime.now(datetime.timezone.utc)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, cn)])
    b = (x509.CertificateBuilder().subject_name(name)
         .issuer_name(issuer.subject if issuer else name)
         .public_key(key.public_key())
         .serial_number(x509.random_serial_number())
         .not_valid_before(now - datetime.timedelta(days=1))
         .not_valid_after(now + datetime.timedelta(days=7))
         .add_extension(x509.BasicConstraints(ca=ca, path_length=None), True)
         .add_extension(x509.SubjectKeyIdentifier.from_public_key(
             key.public_key()), False)
         .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(
             (issuer_key or key).public_key()), False))
    if ca:
        b = b.add_extension(x509.KeyUsage(
            digital_signature=True, content_commitment=False,
            key_encipherment=False, data_encipherment=False,
            key_agreement=False, key_cert_sign=True, crl_sign=True,
            encipher_only=False, decipher_only=False), True)
    if eku:
        b = b.add_extension(x509.ExtendedKeyUsage(eku), False)
    if san:
        b = b.add_extension(x509.SubjectAlternativeName(san), False)
    return key, b.sign(issuer_key or key, hashes.SHA256())


def make_pki(directory):
    """Write the files listed above to ``directory``; returns it."""
    from cryptography import x509
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.serialization import pkcs12
    from cryptography.x509.oid import ExtendedKeyUsageOID

    def pem(cert):
        return cert.public_bytes(serialization.Encoding.PEM)

    def write(name, data):
        with open(os.path.join(directory, name), "wb") as fh:
            fh.write(data)

    ca_key, ca = _cert(CA_NAME, ca=True)
    s_key, s = _cert("localhost", ca_key, ca,
                     eku=[ExtendedKeyUsageOID.SERVER_AUTH],
                     san=[x509.DNSName("localhost"),
                          x509.IPAddress(ipaddress.ip_address("127.0.0.1"))])
    c_key, c = _cert(CLIENT_NAME, ca_key, ca,
                     eku=[ExtendedKeyUsageOID.CLIENT_AUTH])
    o_ca_key, o_ca = _cert("E2E Other CA", ca=True)
    o_key, o = _cert("e2e-stranger", o_ca_key, o_ca,
                     eku=[ExtendedKeyUsageOID.CLIENT_AUTH])
    enc = serialization.BestAvailableEncryption(PASSWORD.encode())
    write("ca.crt", pem(ca))
    write("server.pem", pem(s) + s_key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption()))
    write("client.p12", pkcs12.serialize_key_and_certificates(
        CLIENT_NAME.encode(), c_key, c, [ca], enc))
    write("other-client.p12", pkcs12.serialize_key_and_certificates(
        b"e2e-stranger", o_key, o, [o_ca], enc))
    write("cert-only.pem", pem(c))
    return directory


class Proxy:
    """https://localhost:<free port> -> ``upstream`` (host, port), only for
    a client certificate from the CA in ``pki_dir``."""

    def __init__(self, pki_dir, upstream):
        self.upstream = upstream
        self.accepted = []
        self.refused = []
        self._ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self._ctx.load_cert_chain(os.path.join(pki_dir, "server.pem"))
        self._ctx.load_verify_locations(os.path.join(pki_dir, "ca.crt"))
        self._ctx.verify_mode = ssl.CERT_REQUIRED
        self._loop = asyncio.new_event_loop()
        self._loop.set_exception_handler(self._on_error)
        self._server = self._loop.run_until_complete(
            asyncio.start_server(self._handle, "127.0.0.1", 0))
        self.port = self._server.sockets[0].getsockname()[1]
        self.address = "https://localhost:%d" % self.port
        self._thread = threading.Thread(target=self._loop.run_forever,
                                        name="mtls-proxy", daemon=True)
        self._thread.start()

    def close(self):
        async def stop():
            self._server.close()
            await self._server.wait_closed()
            current = asyncio.current_task()
            tasks = [t for t in asyncio.all_tasks() if t is not current]
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        try:
            asyncio.run_coroutine_threadsafe(stop(), self._loop).result(5)
        except Exception:
            pass
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join(5)
        self._loop.close()

    def _on_error(self, loop, context):
        exc = context.get("exception")
        if isinstance(exc, (ssl.SSLError, ConnectionError)):
            self.refused.append(str(getattr(exc, "reason", None) or exc))
            return
        loop.default_exception_handler(context)

    async def _handle(self, reader, writer):
        # The handshake here, not in start_server: asyncio reports a failed
        # handshake to no one, and the refusals are part of what is tested.
        try:
            await writer.start_tls(self._ctx)
        except (ssl.SSLError, ConnectionError, OSError) as e:
            self.refused.append(str(getattr(e, "reason", None) or e))
            writer.close()
            return
        cert = writer.get_extra_info("peercert") or {}
        self.accepted.append(dict(
            x[0] for x in cert.get("subject", ())).get("commonName", "?"))
        try:
            up_r, up_w = await asyncio.open_connection(*self.upstream)
        except OSError:
            writer.close()
            return
        await asyncio.gather(_pipe(reader, up_w), _pipe(up_r, writer))


async def _pipe(reader, writer):
    try:
        while True:
            data = await reader.read(65536)
            if not data:
                break
            writer.write(data)
            await writer.drain()
    except (ConnectionError, ssl.SSLError, asyncio.IncompleteReadError):
        pass
    finally:
        try:
            writer.close()
        except Exception:
            pass
