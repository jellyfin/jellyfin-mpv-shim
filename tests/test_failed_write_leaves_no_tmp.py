"""A write to a sibling `.tmp` that fails removes the `.tmp` (C17).

One case per site that writes that way and does not go through
`durable.replace_file`.
"""

# Run as a script, this is what puts the repo root on sys.path -- without
# it `jellyfin_mpv_shim` resolves to whatever is pip-installed. A no-op
# under `discover`; tests/test_module_paths.py is the guard.
if __name__ == "__main__":
    import os
    import sys

    sys.path.insert(0, os.path.dirname(
        os.path.dirname(os.path.abspath(__file__))))

import errno
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.argv = [sys.argv[0]]      # importing the shim reaches args.get_args()

from PIL import Image  # noqa: E402

from jellyfin_mpv_shim import input_conf  # noqa: E402
from jellyfin_mpv_shim.conf import Settings  # noqa: E402
from jellyfin_mpv_shim.mpvtk import metrics, rawimage  # noqa: E402


def _full_disk(*_a, **_k):
    raise OSError(errno.ENOSPC, "No space left on device")


class FailedWriteLeavesNoTmpTest(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory(prefix="jms-tmpclean-")
        self.addCleanup(d.cleanup)
        self.dir = d.name

    def leftovers(self):
        return [n for n in os.listdir(self.dir) if ".tmp" in n]

    def test_input_conf(self):
        s = Settings().parse_obj({"kb_pause": "P"})
        path = os.path.join(self.dir, "input.conf")
        with mock.patch("os.replace", _full_disk):
            self.assertEqual(input_conf.migrate(s, path), [])
        self.assertEqual(s.kb_pause, "P")
        self.assertEqual(self.leftovers(), [])

    def test_input_conf_on_a_refused_rename(self):
        """Windows refuses a rename over a file another process holds. The
        user's input.conf must come through untouched, with nothing beside
        it: mpv reads that file, and nothing of ours would ever recover a
        `.tmprec` there (C15)."""
        s = Settings().parse_obj({"kb_pause": "P"})
        path = os.path.join(self.dir, "input.conf")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("a cycle pause\n")

        def refused(*_a, **_k):
            raise PermissionError(errno.EACCES, "Access is denied")

        with mock.patch("os.replace", refused):
            self.assertEqual(input_conf.migrate(s, path), [])
        with open(path, encoding="utf-8") as fh:
            self.assertEqual("a cycle pause\n", fh.read())
        self.assertEqual(s.kb_pause, "P")
        self.assertEqual(self.leftovers(), [])

    def test_input_conf_on_an_unencodable_binding(self):
        """A lone surrogate fails the write with UnicodeEncodeError, not an
        OSError."""
        s = Settings().parse_obj({"kb_pause": "\ud800"})
        path = os.path.join(self.dir, "input.conf")
        with self.assertLogs("input_conf", "WARNING"):
            self.assertEqual(input_conf.migrate(s, path), [])
        self.assertEqual(self.leftovers(), [])

    def test_metrics_cache(self):
        path = os.path.join(self.dir, "mpvtk-metrics.json")
        with mock.patch.object(metrics, "_cache_path", lambda: path), \
                mock.patch("os.replace", _full_disk):
            data = metrics.measure_font()
        if data is None:
            self.skipTest("no measurable font here")
        self.assertEqual(self.leftovers(), [])

    def test_rawimage(self):
        path = os.path.join(self.dir, "tile.bgra")
        with mock.patch("os.replace", _full_disk), \
                self.assertRaises(OSError):
            rawimage.write_bgra(Image.new("RGBA", (2, 2)), path)
        self.assertEqual(self.leftovers(), [])


if __name__ == "__main__":
    unittest.main()
