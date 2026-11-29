"""mpv gets a server's TLS files for that server's URLs only.

``tls-ca-file``, ``tls-cert-file``, ``tls-key-file`` and ``tls-verify`` are
global mpv options that outlive the file they were set for, so
`PlayerManager._apply_mpv_tls` runs before every load and sets all of them:
the server's files for a server URL, mpv's own values for anything else.
"""

if __name__ == "__main__":
    import os
    import sys

    sys.path.insert(0, os.path.dirname(
        os.path.dirname(os.path.abspath(__file__))))

import sys
import unittest
from unittest import mock

sys.argv = [sys.argv[0]]

from jellyfin_mpv_shim import certificates   # noqa: E402

SERVER = "https://jf.example.invalid:8920"
FILES = {"tls-ca-file": "/c/ca.pem", "tls-cert-file": "/c/client.crt.pem",
         "tls-key-file": "/c/client.key.pem", "tls-verify": True}


class _FakePlayer:
    """Records `set` commands; reads back what an mpv.conf left there."""

    def __init__(self, conf=None):
        self.sets = []
        self.values = {"tls_ca_file": "", "tls_cert_file": "",
                       "tls_key_file": "", "tls_verify": False}
        self.values.update(conf or {})

    def __getattr__(self, name):
        values = self.__dict__.get("values", {})
        if name in values:
            return values[name]
        raise AttributeError(name)

    def command(self, *args):
        assert args[0] == "set", args
        self.sets.append(args[1:])
        self.values[args[1].replace("-", "_")] = args[2]


def _manager(player):
    from jellyfin_mpv_shim.player import PlayerManager
    pm = PlayerManager.__new__(PlayerManager)
    pm._player = player
    pm._mpv_alive = True
    return pm


def _fake_props(url):
    return dict(FILES) if url.startswith(SERVER) else {}


class MpvTlsTest(unittest.TestCase):
    def setUp(self):
        p = mock.patch.object(certificates, "mpv_properties", _fake_props)
        p.start()
        self.addCleanup(p.stop)

    def test_a_server_url_gets_its_files(self):
        player = _FakePlayer()
        _manager(player)._apply_mpv_tls(SERVER + "/Videos/1/stream")
        got = dict((name, value) for name, value in player.sets)
        self.assertEqual(got["tls-ca-file"], FILES["tls-ca-file"])
        self.assertEqual(got["tls-cert-file"], FILES["tls-cert-file"])
        self.assertEqual(got["tls-key-file"], FILES["tls-key-file"])
        self.assertEqual(got["tls-verify"], "yes")

    def test_the_next_non_server_load_clears_them(self):
        player = _FakePlayer()
        pm = _manager(player)
        pm._apply_mpv_tls(SERVER + "/Videos/1/stream")
        player.sets.clear()
        pm._apply_mpv_tls("https://www.youtube.com/watch?v=trailer")
        got = dict(player.sets)
        self.assertEqual(got["tls-cert-file"], "")
        self.assertEqual(got["tls-key-file"], "")
        self.assertEqual(got["tls-ca-file"], "")
        self.assertEqual(got["tls-verify"], "no")

    def test_mpv_conf_values_come_back(self):
        player = _FakePlayer({"tls_ca_file": "/etc/mine.pem",
                              "tls_verify": True})
        pm = _manager(player)
        pm._apply_mpv_tls(SERVER + "/a")
        pm._apply_mpv_tls("/local/file.mkv")
        got = dict(player.sets[-4:])
        self.assertEqual(got["tls-ca-file"], "/etc/mine.pem")
        self.assertEqual(got["tls-verify"], "yes")

    def test_a_dead_mpv_is_not_touched(self):
        player = _FakePlayer()
        pm = _manager(player)
        pm._mpv_alive = False
        pm._apply_mpv_tls(SERVER + "/a")
        self.assertEqual(player.sets, [])

    def test_a_refused_option_does_not_stop_the_load(self):
        player = _FakePlayer()

        def refuse(*args):
            raise RuntimeError("no")

        player.command = refuse
        _manager(player)._apply_mpv_tls(SERVER + "/a")   # does not raise


if __name__ == "__main__":
    unittest.main()
