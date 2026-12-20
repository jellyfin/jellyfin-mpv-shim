"""A TCP relay the test owns, so a test can take the network away.

The app is pointed at the relay's address, never at the server's, and the
relay forwards to the server. Three modes:

* ``pass``  — forward both ways.
* ``cut``   — every open connection is closed, and a new one is accepted and
  closed at once. Fails fast on Linux **and** Windows, where a *closed* port
  does not: Windows retries a refused loopback SYN for about two seconds.
* ``stall`` — every open connection stops forwarding, and a new one is
  accepted and held without being connected upstream. This is an established
  read timeout, not a SYN drop; nothing here claims to be one.

Leaving ``stall`` resets every stalled connection rather than delivering what
it buffered: late bytes would arrive at a moment no test chose. A request
forwarded before the stall began cannot be taken back, and tests must not
assume it can.

``Relay(..., tls=make_tls(dir))`` serves https instead, terminating TLS
here and forwarding plain HTTP, so what passes can still be read.

Plain HTTP upstream, like the QA server, so the relay can read what passes:
``requests`` is every HTTP request line the app sent, in order, and
``redirects`` is every 3xx the server answered (a redirect could move the app
off the relay's address). The plan this implements is
~/Desktop/mpv-shim-offline-e2e-plan.md, "Architecture" item 5.
"""

import os
import re
import shutil
import socket
import ssl
import subprocess
import threading
import time

_REQUEST_LINE = re.compile(
    rb"(GET|POST|PUT|DELETE|HEAD|OPTIONS|PATCH) (\S+) HTTP/1\.[01]\r\n")
_STATUS_LINE = re.compile(rb"^HTTP/1\.[01] (3\d\d) ")
_RANGE = re.compile(rb"\r\nRange: *([^\r\n]+)", re.I)
_TOKEN = re.compile(rb'(?:Token="([^"]+)"|X-Emby-Token: *([^\r\n]+)|'
                    rb'[?&]api_key=([^&\s]+))', re.I)


def make_tls(directory):
    """A CA and a leaf for ``localhost``/127.0.0.1 it signed, made with
    `openssl` in ``directory``. Returns ``(server context, CA file)``, or
    None when `openssl` is not installed."""
    if not shutil.which("openssl"):
        return None
    ca, ca_key = (os.path.join(directory, n) for n in ("ca.pem", "ca.key"))
    leaf, key, csr, ext = (os.path.join(directory, n) for n in (
        "leaf.pem", "leaf.key", "leaf.csr", "leaf.ext"))

    def run(*args):
        subprocess.run(["openssl"] + list(args), check=True,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    run("req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2",
        "-subj", "/CN=jms-e2e CA", "-keyout", ca_key, "-out", ca,
        # Python 3.13 verifies strictly: a CA without key usage is refused.
        "-addext", "basicConstraints=critical,CA:TRUE",
        "-addext", "keyUsage=critical,keyCertSign,cRLSign")
    run("req", "-newkey", "rsa:2048", "-nodes", "-subj", "/CN=localhost",
        "-keyout", key, "-out", csr)
    with open(ext, "w", encoding="utf-8") as fh:
        fh.write("subjectAltName=DNS:localhost,IP:127.0.0.1\n"
                 "basicConstraints=CA:FALSE\n"
                 "keyUsage=critical,digitalSignature,keyEncipherment\n"
                 "extendedKeyUsage=serverAuth\n"
                 "subjectKeyIdentifier=hash\n"
                 "authorityKeyIdentifier=keyid\n")
    run("x509", "-req", "-in", csr, "-CA", ca, "-CAkey", ca_key,
        "-CAcreateserial", "-days", "2", "-extfile", ext, "-out", leaf)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(leaf, key)
    return ctx, ca


class _Flow:
    def __init__(self, relay, client):
        self.relay = relay
        self.client = client
        self.upstream = None
        self.closed = False
        self.held = False
        #: Index into relay.bodies of the request whose body is still
        #: arriving on this flow, or None.
        self.open_body = None

    def start(self):
        try:
            if self.relay.tls is not None:
                self.client.settimeout(5)
                self.client = self.relay.tls.wrap_socket(self.client,
                                                         server_side=True)
                self.client.settimeout(None)
            self.upstream = socket.create_connection(self.relay.upstream,
                                                     timeout=10)
            self.upstream.settimeout(None)
        except OSError:
            self.close()
            return
        for src, dst, outbound in ((self.client, self.upstream, True),
                                   (self.upstream, self.client, False)):
            threading.Thread(target=self._pump, args=(src, dst, outbound),
                             daemon=True, name="relay-pump").start()

    def _pump(self, src, dst, outbound):
        while not self.closed:
            try:
                data = src.recv(65536)
            except OSError:
                break
            if not data:
                break
            # Held here while stalled, and dropped: a stall that later
            # delivered what it buffered would release bytes at a moment
            # no test chose.
            while self.relay.mode == "stall" and not self.closed:
                time.sleep(0.02)
            if self.closed or self.relay.mode != "pass":
                break
            if outbound and self.relay._matches(self.relay._fail, data):
                break                   # fail(): the connection dies unsent
            if outbound and self.relay._should_hold(data):
                # hold(): this request waits here, not forwarded, until
                # drop_held() closes it (or close()).
                self.held = True
                while self.held and not self.closed:
                    time.sleep(0.02)
                if self.closed:
                    break
            self.relay._observe(data, outbound, self)
            rate = self.relay.rate
            if rate and not outbound:
                time.sleep(len(data) / float(rate))
            try:
                dst.sendall(data)
            except OSError:
                break
        self.close()

    def close(self):
        if self.closed:
            return
        self.closed = True
        for s in (self.client, self.upstream):
            if s is None:
                continue
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                s.close()
            except OSError:
                pass
        self.relay._forget(self)


class Relay:
    """``Relay(("127.0.0.1", 8096))``; ``relay.address`` is what the app is
    given. ``close()`` when done (also a context manager)."""

    def __init__(self, upstream, host="127.0.0.1", tls=None):
        """``tls``: what `make_tls` returns, to serve https."""
        self.tls = tls[0] if tls else None
        self.upstream = upstream
        self._first_upstream = upstream
        self.mode = "pass"
        self.requests = []          # [(method, path)] in the order sent
        #: [(path, bytearray)] for every request carrying a body, in order:
        #: what a stop report SAID. Bodies can arrive in a later chunk than
        #: their request line, so each flow tracks the one still open.
        self.bodies = []
        self.redirects = []         # [status] of every 3xx seen
        self.request_tokens = []    # [(path, token or None)] in order sent
        self.ranges = []            # [(path, Range header)] for ranged GETs
        #: Bytes per second, server -> app, or None: throttle().
        self.rate = None
        self._hold = None           # compiled pattern for hold()
        self._fail = None           # compiled pattern for fail()
        self._flows = set()
        self._held = []             # sockets accepted while stalled
        self._lock = threading.Lock()
        self._listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._listener.bind((host, 0))
        self._listener.listen(64)
        self.port = self._listener.getsockname()[1]
        self._listeners = [self._listener]
        if host == "127.0.0.1":
            # `localhost` tries ::1 first on Windows, and a refused ::1
            # costs 2 s there -- the app's whole probe timeout, so an
            # address named `localhost` looked dead (gate 340-g2).
            try:
                six = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
                six.bind(("::1", self.port))
                six.listen(64)
                self._listeners.append(six)
            except OSError:
                pass        # no IPv6 loopback: nothing to wait on either
        self.address = "%s://%s:%d" % ("https" if tls else "http", host,
                                       self.port)
        self._running = True
        for listener in self._listeners:
            threading.Thread(target=self._accept, args=(listener,),
                             daemon=True, name="relay-accept").start()

    # -- modes ---------------------------------------------------------

    def cut(self):
        self.mode = "cut"
        self._close_all()

    def throttle(self, bytes_per_second=None):
        """Slow what the server sends to ``bytes_per_second`` (None: full
        speed), so a download is still running when the test acts on it.
        Per flow, not shared: a rough cap, not a shaper."""
        self.rate = bytes_per_second

    def stall(self):
        self.mode = "stall"

    def hold(self, path_pattern):
        """Hold every request whose path matches ``path_pattern`` (a regex):
        it is not forwarded until drop_held(). Everything else passes."""
        self._hold = re.compile(path_pattern.encode()
                                if isinstance(path_pattern, str)
                                else path_pattern)

    def held_count(self):
        with self._lock:
            return sum(1 for f in self._flows if f.held)

    def drop_held(self):
        """Close every held request's connection and stop holding. A dropped
        request never reaches the server; the client sees the connection
        die, which is what a network failure mid-request looks like."""
        self._hold = None
        with self._lock:
            held = [f for f in self._flows if f.held]
        for flow in held:
            flow.close()

    def fail(self, path_pattern):
        """Every request whose path matches ``path_pattern`` (a regex) dies
        unsent, its connection closed, until ``fail(None)``. Not hold() plus
        drop_held() in a loop: that re-arms with a gap, and urllib3 retries
        a dropped request at once -- through the gap."""
        self._fail = None if path_pattern is None else re.compile(
            path_pattern.encode() if isinstance(path_pattern, str)
            else path_pattern)

    @staticmethod
    def _matches(pattern, data):
        if pattern is None:
            return False
        m = _REQUEST_LINE.search(data)
        return bool(m and pattern.search(m.group(2)))

    def _should_hold(self, data):
        return self._matches(self._hold, data)

    def repoint(self, upstream):
        """Forward to ``upstream`` from now on: the same address, another
        server behind it. Every open connection is closed first, so none to
        the old server straddles the change (a kept-alive one would carry
        the next request there), and the record starts empty."""
        mode = self.mode
        self.cut()
        self.upstream = upstream
        for seen in (self.requests, self.bodies, self.redirects,
                     self.request_tokens, self.ranges):
            del seen[:]
        if mode != "cut":
            self.restore()

    def restore(self):
        """Back to ``pass``. Anything held or stalled is reset, not
        delivered; the app reconnects on its own."""
        # Close BEFORE leaving stall: a pump holding a buffer checks the mode,
        # and seeing "pass" first would deliver its bytes late.
        if self.mode == "stall":
            self._close_all()
        self.mode = "pass"
        # A retry that connected between that close and the mode change was
        # parked as stalled, and nothing services a parked socket in pass: it
        # hung to the client's read timeout. urllib3 retries a reset at once,
        # so the gap is not hypothetical.
        with self._lock:
            held, self._held = self._held, []
        for s in held:
            try:
                s.close()
            except OSError:
                pass

    def reset(self):
        """Pass everything at full speed, nothing held or failing, and forget
        what was recorded: a relay shared by a class's tests starts each one
        clean, in front of the server it was made for."""
        if self.upstream != self._first_upstream:
            self.repoint(self._first_upstream)
        self.fail(None)
        self.drop_held()
        self.throttle(None)
        self.restore()
        for seen in (self.requests, self.bodies, self.redirects,
                     self.request_tokens, self.ranges):
            del seen[:]

    # -- confirming a fault is really in effect ------------------------

    def probe_refused(self, timeout=3.0):
        """True when a new connection is closed on us: ``cut`` is live."""
        try:
            s = socket.create_connection(("127.0.0.1", self.port),
                                         timeout=timeout)
        except OSError:
            return True
        try:
            s.settimeout(timeout)
            s.sendall(b"GET /System/Info/Public HTTP/1.1\r\nHost: x\r\n\r\n")
            return s.recv(1) == b""
        except OSError:
            return True
        finally:
            s.close()

    def probe_silent(self, wait=1.0):
        """True when a new connection gets no HTTP answer in ``wait``
        seconds: ``stall`` is live. It may well connect -- that is the
        point of a stall."""
        try:
            s = socket.create_connection(("127.0.0.1", self.port), timeout=3)
        except OSError:
            return False
        try:
            s.settimeout(wait)
            s.sendall(b"GET /System/Info/Public HTTP/1.1\r\nHost: x\r\n\r\n")
            try:
                s.recv(1)       # any answer, even a close, is not silence
            except socket.timeout:
                return True
            except OSError:
                pass
            return False
        finally:
            s.close()

    # -- internals -----------------------------------------------------

    def _accept(self, listener):
        while self._running:
            try:
                client, _ = listener.accept()
            except OSError:
                return
            if self.mode == "cut":
                client.close()
                continue
            if self.mode == "stall":
                with self._lock:
                    self._held.append(client)
                continue
            flow = _Flow(self, client)
            with self._lock:
                self._flows.add(flow)
            flow.start()

    def _observe(self, data, outbound, flow=None):
        with self._lock:
            if outbound:
                starts = list(_REQUEST_LINE.finditer(data))
                if not starts and flow is not None \
                        and flow.open_body is not None:
                    self.bodies[flow.open_body][1].extend(data)
                for i, m in enumerate(starts):
                    end = starts[i + 1].start() if i + 1 < len(starts) \
                        else len(data)
                    head, sep, rest = data[m.start():end].partition(
                        b"\r\n\r\n")
                    if m.group(1) in (b"POST", b"PUT") and flow is not None:
                        self.bodies.append((m.group(2).decode("latin-1"),
                                            bytearray(rest if sep else b"")))
                        flow.open_body = len(self.bodies) - 1
                    elif flow is not None:
                        flow.open_body = None
                    self.requests.append((m.group(1).decode(),
                                          m.group(2).decode("latin-1")))
                    r = _RANGE.search(head)
                    if r:
                        self.ranges.append((m.group(2).decode("latin-1"),
                                            r.group(1).decode("latin-1")))
                    tail = data[m.start():m.start() + 4096]
                    t = _TOKEN.search(tail)
                    token = next((g for g in t.groups() if g), None) if t \
                        else None
                    self.request_tokens.append(
                        (m.group(2).decode("latin-1"),
                         token.decode("latin-1").strip() if token else None))
            else:
                m = _STATUS_LINE.match(data)
                if m:
                    self.redirects.append(int(m.group(1)))

    def _forget(self, flow):
        with self._lock:
            self._flows.discard(flow)

    def _close_all(self):
        with self._lock:
            flows, self._flows = list(self._flows), set()
            held, self._held = self._held, []
        for flow in flows:
            flow.close()
        for s in held:
            try:
                s.close()
            except OSError:
                pass

    def open_flows(self):
        with self._lock:
            return len(self._flows)

    def close(self):
        self._running = False
        for listener in self._listeners:
            try:
                listener.close()
            except OSError:
                pass
        self._close_all()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
