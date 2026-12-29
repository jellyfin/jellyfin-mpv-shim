"""The security promises in the README, tested with real mpv and two fake servers.

"home" plays your Jellyfin server; "other" is a stranger that must never be sent
the token. mpv is given a deliberately unsafe mpv.conf.

Run from the mini folder:  python -m unittest discover tests
"""

import json
import os
import shutil
import ssl
import stat
import subprocess
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

import certifi

from mini_shim import config
from mini_shim.app import App, valid_ids
from mini_shim.player import Player
from mini_shim.server import Listener, Server, ServerError, clean_address

TOKEN = "5ec2e7" * 5
ITEM = "a" * 32
UNSAFE_CONF = """
vo=null
ao=null
tls-verify=no
ytdl=yes
keep-open=yes
load-unsafe-playlists=yes
access-references=yes
stream-lavf-o=max_redirects=5
"""


class FakeServer:
    """Serves fixed answers and remembers every request."""

    def __init__(self, tls=None):
        self.routes = {}  # path -> bytes, JSON-able, or ("redirect", url)
        self.requests = []  # (method, path with query, Authorization, body)
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def answer(self):
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                fake.requests.append((self.command, self.path,
                                      self.headers.get("Authorization") or "", body))
                reply = fake.routes.get(self.path.split("?")[0])
                if reply is None:
                    self.send_response(404)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if isinstance(reply, tuple):
                    self.send_response(307)
                    self.send_header("Location", reply[1])
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if not isinstance(reply, bytes):
                    reply = json.dumps(reply).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(reply)))
                self.end_headers()
                try:
                    self.wfile.write(reply)
                except OSError:
                    pass  # mpv hung up

            do_GET = do_POST = do_DELETE = answer

            def log_message(self, *args):
                pass

        class Quiet(ThreadingHTTPServer):
            daemon_threads = True

            def handle_error(self, *args):
                pass  # refused TLS handshakes are the point of some tests

        self.httpd = Quiet(("127.0.0.1", 0), Handler)
        if tls:
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(*tls)
            self.httpd.socket = context.wrap_socket(self.httpd.socket, server_side=True)
        self.address = "%s://127.0.0.1:%d" % ("https" if tls else "http",
                                              self.httpd.server_port)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


class Case(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dir = Path(tempfile.mkdtemp())
        cls.addClassCleanup(shutil.rmtree, cls.dir)
        (cls.dir / "mpv.conf").write_text(UNSAFE_CONF)
        subprocess.run(
            ["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "sine=d=20",
             str(cls.dir / "a.mka")], check=True)
        cls.media = (cls.dir / "a.mka").read_bytes()
        cls.cert = str(cls.dir / "cert.pem"), str(cls.dir / "key.pem")
        subprocess.run(
            ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2",
             "-subj", "/CN=test", "-addext", "subjectAltName=IP:127.0.0.1",
             "-out", cls.cert[0], "-keyout", cls.cert[1]],
            check=True, capture_output=True)

    def fake(self, **options):
        server = FakeServer(**options)
        self.addCleanup(server.close)
        return server

    def server(self, fake, **options):
        s = Server(fake.address, "dev", "Test", TOKEN, "user", **options)
        self.addCleanup(s.http.close)
        return s

    def settings(self):
        return {**config.DEFAULTS, "mpv_config_dir": str(self.dir)}

    def play(self, url, ca_file="", is_transcode=False):
        """Load a URL in mpv. Returns "loaded", or "ended" if it would not play."""
        result, done = [], threading.Event()

        def post(name, *args):
            if name in ("loaded", "ended"):
                result.append(name)
                done.set()
        player = Player(post, self.settings(), TOKEN, ca_file or certifi.where())
        self.addCleanup(player.close)
        player.load(url, 'A, "title" %5%', 0, is_transcode)
        self.assertTrue(done.wait(10), "mpv did nothing")
        time.sleep(0.3)
        return result[0]


class TokenGoesNowhereElse(Case):
    def test_requests_do_not_follow_redirects(self):
        home, other = self.fake(), self.fake()
        home.routes["/Users/AuthenticateByName"] = ("redirect", other.address + "/x")
        with self.assertRaisesRegex(ServerError, "redirects"):
            self.server(home).login("bob", "hunter2")
        self.assertEqual(other.requests, [])

    def test_websocket_does_not_follow_redirects(self):
        home, other = self.fake(), self.fake()
        home.routes["/socket"] = ("redirect", other.address.replace("http", "ws") + "/x")
        with self.assertRaises(Exception):
            Listener(self.server(home), None, None).listen()
        self.assertIn(TOKEN, home.requests[0][2])
        self.assertEqual(other.requests, [])

    def test_mpv_plays_from_home_with_the_header(self):
        home = self.fake()
        home.routes["/v"] = self.media
        self.assertEqual(self.play(home.address + "/v"), "loaded")
        self.assertIn(TOKEN, home.requests[0][2])

    def test_mpv_does_not_follow_redirects(self):
        for is_transcode in (False, True):
            home, other = self.fake(), self.fake()
            other.routes["/v"] = self.media
            home.routes["/v"] = ("redirect", other.address + "/v")
            self.assertEqual(
                self.play(home.address + "/v", is_transcode=is_transcode), "ended")
            self.assertEqual(other.requests, [])

    def test_playlists_posing_as_media_are_not_followed(self):
        home, other = self.fake(), self.fake()
        other.routes["/v"] = self.media
        link = other.address + "/v"
        for name, text in {
            "/a": f"#EXTM3U\n{link}\n",
            "/a.m3u": f"{link}\n",
            "/a.m3u8": "#EXTM3U\n#EXT-X-TARGETDURATION:20\n#EXTINF:20,\n"
                       f"{link}\n#EXT-X-ENDLIST\n",
            "/a.edl": f"# mpv EDL v0\n{link}\n",
            "/a.pls": f"[playlist]\nFile1={link}\n",
        }.items():
            with self.subTest(name):
                home.routes[name] = text.encode()
                self.play(home.address + name)
                self.assertFalse([r for r in other.requests if TOKEN in str(r)])

    def test_subtitles_on_other_sites_are_skipped(self):
        home, other = self.fake(), self.fake()
        subtitle = {"Type": "Subtitle", "IsExternal": True, "DeliveryMethod": "External"}
        app = self.cast(home, [
            {**subtitle, "Index": 0, "IsExternalUrl": True,
             "DeliveryUrl": other.address + "/s.srt"},
            {**subtitle, "Index": 1, "DeliveryUrl": "/s.srt?ApiKey=" + TOKEN}])
        self.assertEqual(other.requests, [])
        self.assertIn(1, app.playing.subtitle_ids)
        self.assertNotIn(0, app.playing.subtitle_ids)

    def cast(self, home, streams=()):
        """Cast one item to a whole App, minus the websocket."""
        home.routes.update({
            "/Items": {"Items": [{"Id": ITEM, "Name": "Film"}]},
            f"/Items/{ITEM}/PlaybackInfo": {"PlaySessionId": "s", "MediaSources": [
                {"Id": ITEM, "SupportsDirectPlay": True, "MediaStreams": list(streams)}]},
            f"/Videos/{ITEM}/stream": self.media,
            "/s.srt": b"1\n00:00:01,000 --> 00:00:09,000\nHi\n",
            "/Sessions/Playing": {}, "/Sessions/Playing/Progress": {},
            "/Sessions/Playing/Stopped": {},
        })
        app = App(self.server(home), self.settings())
        self.addCleanup(app.player.close)
        app.handle("remote", ("Play", {"PlayCommand": "PlayNow", "ItemIds": [ITEM]}))
        end = time.monotonic() + 10
        while not (app.playing and app.playing.loaded) and time.monotonic() < end:
            name, args = app.events.get(timeout=10)
            app.handle(name, args)
        self.assertTrue(app.playing and app.playing.loaded)
        return app

    def test_token_is_never_in_a_url(self):
        home = self.fake()
        self.cast(home, [{"Type": "Subtitle", "IsExternal": True, "Index": 0,
                          "DeliveryMethod": "External",
                          "DeliveryUrl": f"/s.srt?a=1&api_key={TOKEN}"}])
        paths = [r[1] for r in home.requests]
        self.assertIn("/s.srt?a=1", paths)
        self.assertFalse([p for p in paths if TOKEN in p])
        self.assertTrue(all(TOKEN in r[2] for r in home.requests))

    def test_the_server_cannot_name_another_host(self):
        server = self.server(self.fake())
        for path in ("http://evil.example/x", "//evil.example/x", "@evil.example/x", ""):
            with self.assertRaises(ServerError):
                server.media_url(path)

    def test_netrc_does_not_replace_the_token(self):
        home = self.fake()
        home.routes["/x"] = {}
        netrc = self.dir / "netrc"
        netrc.write_text("machine 127.0.0.1 login a password b\n")
        with mock.patch.dict(os.environ, NETRC=str(netrc)):
            self.server(home).request("GET", "/x")
        self.assertIn(TOKEN, home.requests[0][2])

    def test_token_is_removed_from_mpv_messages(self):
        player = Player(None, self.settings(), TOKEN, certifi.where())
        with self.assertLogs("mini_shim.player") as logs:
            player._log("error", "ffmpeg", f"bad header {TOKEN}\n")
        self.assertNotIn(TOKEN, logs.output[0])


class CertificatesAreChecked(Case):
    def test_unknown_certificate_is_refused_everywhere(self):
        home = self.fake(tls=self.cert)
        home.routes["/v"] = self.media
        server = self.server(home)
        with self.assertRaisesRegex(ServerError, "certificate"):
            server.request("GET", "/v")
        with self.assertRaises(ssl.SSLError):
            Listener(server, None, None).listen()
        self.assertEqual(self.play(home.address + "/v", server.ca_file), "ended")
        self.assertEqual(home.requests, [])

    def test_own_ca_file_is_accepted(self):
        home = self.fake(tls=self.cert)
        home.routes.update({"/v": self.media, "/x": {}})
        server = self.server(home, ca_file=self.cert[0])
        server.request("GET", "/x")
        self.assertEqual(self.play(home.address + "/v", server.ca_file), "loaded")

    def test_transcode_segments_are_checked_too(self):
        good, bad = self.fake(tls=self.cert), self.fake(tls=self.other_cert())
        bad.routes["/s"] = self.media
        good.routes["/v.m3u8"] = (
            "#EXTM3U\n#EXT-X-TARGETDURATION:20\n#EXTINF:20,\n"
            f"{bad.address}/s\n#EXT-X-ENDLIST\n").encode()
        self.play(good.address + "/v.m3u8", self.cert[0], is_transcode=True)
        self.assertTrue(good.requests)
        self.assertEqual(bad.requests, [])

    def other_cert(self):
        pair = str(self.dir / "cert2.pem"), str(self.dir / "key2.pem")
        subprocess.run(
            ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2",
             "-subj", "/CN=other", "-addext", "subjectAltName=IP:127.0.0.1",
             "-out", pair[0], "-keyout", pair[1]], check=True, capture_output=True)
        return pair


class RemoteInput(Case):
    def test_only_listed_commands_do_anything(self):
        app = App(self.server(self.fake()), self.settings())
        app.playing = mock.Mock(loaded=True)
        app.player = mock.MagicMock()
        for kind, data in (
                ("GeneralCommand", {"Name": "SendString", "Arguments": {"String": "x"}}),
                ("GeneralCommand", {"Name": "run"}),
                ("Playstate", {"Command": "quit"}),
                ("RestartRequired", {}), ("__init__", {})):
            app.on_remote(kind, data)
        self.assertEqual(app.player.mock_calls, [])

    def test_volume_and_ids_are_checked(self):
        app = App(self.server(self.fake()), self.settings())
        app.playing, app.player = mock.Mock(loaded=True), mock.MagicMock()
        app.on_remote("GeneralCommand",
                      {"Name": "SetVolume", "Arguments": {"Volume": "9999"}})
        app.player.mpv.__setitem__.assert_called_once_with("volume", 100)
        self.assertEqual(valid_ids([ITEM, "../../Users", 5, None, "a?b"]), [ITEM])

    def test_malformed_messages_are_survived(self):
        listener = Listener(self.server(self.fake()), self.fail, None)
        for text in ("{", "[]", "5", '{"MessageType": "Play"}', '{"Data": {}}'):
            listener.handle(text)
        app = App(self.server(self.fake()), self.settings())
        with self.assertLogs("mini_shim", "ERROR"):
            app.handle("remote", ("Play", {"ItemIds": [ITEM], "StartIndex": "x"}))

    def test_addresses(self):
        self.assertEqual(clean_address(" jf.example.com/sub/ "),
                         "https://jf.example.com/sub")
        for bad in ("file:///etc/passwd", "https://", "https://a:b@host", "http://h:x"):
            with self.assertRaises(ValueError):
                clean_address(bad)

    def test_a_token_cannot_smuggle_in_headers(self):
        with self.assertRaises(ValueError):
            Server("http://h", "d", "n", "abc\r\nX: y")


class Files(Case):
    @unittest.skipIf(os.name == "nt", "Windows uses folder permissions")
    def test_login_file_is_private(self):
        folder = self.dir / "new"
        with mock.patch.dict(os.environ, MINI_SHIM_CONFIG=str(folder)):
            old = os.umask(0)
            try:
                config.save_login({"token": TOKEN})
            finally:
                os.umask(old)
            self.assertEqual(stat.S_IMODE((folder / "login.json").stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(folder.stat().st_mode), 0o700)
            self.assertEqual(config.load_login(), {"token": TOKEN})

    def test_no_shell_and_no_listening_socket_in_the_code(self):
        for path in Path(config.__file__).parent.glob("*.py"):
            text = path.read_text(encoding="utf-8")
            for word in ("subprocess", "os.system", "os.popen", "eval(", "exec(",
                         "pickle", ".listen(", ".bind(", "input-ipc"):
                if word == ".listen(":
                    text = text.replace("self.listen()", "")
                self.assertNotIn(word, text, path.name)


if __name__ == "__main__":
    unittest.main()
