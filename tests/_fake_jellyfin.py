"""A Jellyfin server small enough to hold still, on a real socket.

For the sign-in rules (`clients.py`, `sign_in.py`). The apiclient under test
is the real one, so what it does to an address, a redirect or a refused token
is what happens here too. The rule this models and everything rests on:
**a server holds one token per account and device, and issuing one cancels
the last** (measured on 10.11 and 12.0,
.git/triage/2026-12-12-stack-review/probes).
"""

import errno
import json
import socket
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock


class FakeJellyfin:
    def __init__(self, server_id="SRV", name="Home", users=("alice", "bob")):
        self.id = server_id
        self.name = name
        self.version = "10.11.0"
        #: What /System/Info/Public reports as LocalAddress. None leaves the
        #: field out, so no test signing in at a name is offered one unasked.
        self.local_address = None
        self.users = {u.lower(): "id-" + u.lower() for u in users}
        self.tokens = {}            # token -> (user id, device id)
        self.seen = []              # (door port, path, token)
        #: Set to a status and every request carrying a token gets it.
        self.broken = None
        #: ...or only the requests carrying this one.
        self.broken_token = None
        #: ...or only at this door (its port).
        self.broken_door = None
        #: A server that does not cancel the old token.
        self.keeps_tokens = False
        #: {"before"|"after": Event}: hold a sign-in, before or after the
        #: token is issued, until the event is set. `held` says it got there.
        #: "connect" holds every request that carries a token instead.
        self.hold = {}
        self.held = threading.Event()
        self.approved = None        # user a Quick Connect is approved for
        self.lock = threading.Lock()
        self._doors = []

    def issue(self, user, device):
        with self.lock:
            uid = self.users[user.lower()]
            for token, owner in list(self.tokens.items()):
                if owner == (uid, device) and not self.keeps_tokens:
                    del self.tokens[token]
            token = uuid.uuid4().hex
            self.tokens[token] = (uid, device)
            return token

    def door(self, host="127.0.0.1", moves_to=""):
        """Open one address for this server. Returns its URL. ``localhost``
        is a *name*, which the shim always takes for a public address.
        ``moves_to``: redirect everything under that path (``/jellyfin``), as
        a reverse proxy does. Not to another host: `requests` drops the
        sign-in's header on the way there, so nobody signs in over one."""
        server = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _token(self):
                auth = self.headers.get("Authorization") or ""
                return auth.split('Token="')[1].split('"')[0] \
                    if 'Token="' in auth else None

            def _device(self):
                auth = self.headers.get("Authorization") or ""
                return auth.split('DeviceId="')[1].split('"')[0] \
                    if 'DeviceId="' in auth else None

            def _send(self, status, body=None):
                data = json.dumps(body).encode()
                try:
                    self.send_response(status)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                except OSError:
                    pass            # nobody is waiting any more

            def _signed_in(self, user):
                for when in ("before", "after"):
                    if when == "after":
                        token = server.issue(user, self._device())
                    if when in server.hold:
                        server.held.set()
                        server.hold[when].wait(10)
                self._send(200, {"AccessToken": token, "ServerId": server.id,
                                 "User": {"Id": server.users[user.lower()],
                                          "Name": user}})

            def _answer(self, body):
                path = self.path.split("?")[0].lower()
                token = self._token()
                server.seen.append((self.server.server_port, path, token))
                if moves_to and not path.startswith(moves_to):
                    self.send_response(307)
                    self.send_header("Location", moves_to + self.path)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                path = path[len(moves_to):]
                public = {"Id": server.id, "ServerName": server.name,
                          "Version": server.version}
                if server.local_address:
                    public["LocalAddress"] = server.local_address
                if path == "/system/info/public":
                    return self._send(200, public)
                if path == "/users/authenticatebyname":
                    user = body.get("username") or ""
                    if user.lower() not in server.users \
                            or body.get("Pw") != "pw":
                        return self._send(401)
                    return self._signed_in(user)
                if path == "/quickconnect/enabled":
                    return self._send(200, True)
                if path == "/quickconnect/initiate":
                    return self._send(200, {"Secret": "s", "Code": "123456"})
                if path == "/quickconnect/connect":
                    return self._send(
                        200, {"Authenticated": bool(server.approved)})
                if path == "/users/authenticatewithquickconnect":
                    return self._signed_in(server.approved)
                if token and "connect" in server.hold:
                    server.held.set()
                    server.hold["connect"].wait(10)
                if server.broken and server.broken_token in (None, token) \
                        and server.broken_door in (
                            None, self.server.server_port):
                    return self._send(server.broken)
                if token not in server.tokens:
                    return self._send(401)
                if path == "/users/me":
                    return self._send(200, {"Id": server.tokens[token][0]})
                return self._send(200, public)

            def do_GET(self):
                self._answer({})

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                self._answer(json.loads(self.rfile.read(n) or b"{}"))

        httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        httpd.daemon_threads = True
        threading.Thread(target=httpd.serve_forever, args=(0.02,),
                         daemon=True).start()
        self._doors.append(httpd)
        return "http://%s:%d" % (host, httpd.server_port)

    def close(self):
        for event in self.hold.values():
            event.set()
        for httpd in self._doors:
            httpd.shutdown()
            httpd.server_close()
        self._doors = []


def _loopback_only(case):
    """Names resolve to the fake's doors and to nothing else. Nobody listens
    on port 1 or off this machine, and those refuse at once: Windows asks a
    closed port again for seconds, on ::1 before 127.0.0.1, and a probe of
    "10.0.0.5" would reach somebody's real machine."""
    real = socket.getaddrinfo

    def lookup(host, port, *a, **k):
        host = host.decode() if isinstance(host, bytes) else host
        if not port:
            return real(host, port, *a, **k)    # whose name, not a connect
        if host not in ("localhost", "127.0.0.1") or port == 1:
            raise ConnectionRefusedError(errno.ECONNREFUSED, "nobody there")
        return real("127.0.0.1", port, *a, **k)

    patcher = mock.patch.object(socket, "getaddrinfo", lookup)
    patcher.start()
    case.addCleanup(patcher.stop)


def client_manager(case, profiles, on_lan=False):
    """A real ``ClientManager`` over a real ``UserManager`` in a temporary
    folder, without its health check and its websockets.

    ``profiles``: ``{id: [credential, ...]}``, the first one active.
    ``case.users()`` is the registry. ``on_lan`` is what asking the resolver
    about a saved address answers.
    """
    import os
    import shutil
    import tempfile

    from jellyfin_mpv_shim import clients, conf, users

    _loopback_only(case)
    tmp = tempfile.mkdtemp()
    case.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
    case.users_file = os.path.join(tmp, "users.json")
    with open(case.users_file, "w", encoding="utf-8") as f:
        json.dump({"active": next(iter(profiles)), "users": [
            {"id": p, "name": p, "device_id": "dev-" + p,
             "credentials": creds} for p, creds in profiles.items()]}, f)

    def start(*a, **k):
        patcher = mock.patch.object(*a, **k)
        patcher.start()
        case.addCleanup(patcher.stop)

    start(users.conffile, "get",
          side_effect=lambda app, f, create=False: os.path.join(tmp, f))
    um = users.UserManager()
    start(clients, "userManager", um)
    start(users, "userManager", um)
    start(conf.settings, "health_check_interval", None)
    start(conf.settings, "work_offline", False)
    start(clients, "resolved_host_is_private", lambda address: on_lan)
    start(clients, "QUICK_CONNECT_POLL_SECS", 0.02)
    cm = clients.ClientManager()
    case.addCleanup(cm.stop)
    cm.setup_client = lambda client, server, do_retries=True: None
    cm.load_credentials()
    return cm, um


class InBackground:
    """One blocking call on a thread of its own."""

    def __init__(self, fn, *a, **k):
        self.result = None
        self.error = None

        def run():
            try:
                self.result = fn(*a, **k)
            except BaseException as e:
                self.error = e
        self.thread = threading.Thread(target=run, daemon=True)
        self.thread.start()

    def join(self, timeout=10):
        self.thread.join(timeout)
        if self.thread.is_alive():
            raise AssertionError("still running after %s s" % timeout)
        if self.error is not None:
            raise self.error
        return self.result
