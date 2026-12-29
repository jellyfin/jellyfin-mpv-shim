"""`ignore_ssl_cert` reaches mpv, for files from the Jellyfin server only.

mpv 0.42 checks certificates by default, so without this the app signed in and
browsed, but nothing played. The option goes into the ``loadfile`` command:
set globally, it would also cover the next file, from any host.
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

from jellyfin_mpv_shim import player  # noqa: E402
from jellyfin_mpv_shim.conf import settings  # noqa: E402

SERVER = "https://jf.example.invalid:8920"
STREAM = SERVER + "/Videos/1/stream"


class IgnoreSslCertTest(unittest.TestCase):
    def load(self, url, start=None, ignore=True, client=True):
        pm = player.PlayerManager.__new__(player.PlayerManager)
        pm._player = mock.Mock()
        video = mock.Mock()
        video.client.config.data = {"auth.server": SERVER}
        if not client:
            video.client = None
        with mock.patch.object(settings, "ignore_ssl_cert", ignore):
            pm._load_url(url, start, video)
        return pm._player.mock_calls

    def test_a_file_from_the_server_is_not_verified(self):
        self.assertEqual(
            [mock.call.command("loadfile", STREAM, "replace", -1,
                               "tls-verify=no")], self.load(STREAM))

    def test_with_a_resume_position_too(self):
        self.assertEqual(
            [mock.call.command("loadfile", STREAM, "replace", -1,
                               "tls-verify=no,start=12.500")],
            self.load(STREAM, 12.5))

    def test_other_hosts_and_local_files_are_loaded_as_before(self):
        for url in ("https://other.example.invalid/x.mkv",
                    "https://jf.example.invalid/x.mkv", "/film.mkv"):
            with self.subTest(url):
                self.assertEqual([mock.call.play(url)], self.load(url))

    def test_an_offline_copy_has_no_server(self):
        self.assertEqual([mock.call.play("/film.mkv")],
                         self.load("/film.mkv", client=False))

    def test_without_the_setting_mpv_decides(self):
        self.assertEqual([mock.call.play(STREAM)],
                         self.load(STREAM, ignore=False))


if __name__ == "__main__":
    unittest.main()
