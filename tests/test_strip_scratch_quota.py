"""A full or quota-limited scratch tmpfs diverts strips to ~/.cache.

Ubuntu 26.04 and Arch mount /run/user and /dev/shm with a per-user
``usrquota``, which ``shutil.disk_usage`` cannot see, so ``cache_dir`` picks
a tmpfs that then refuses writes with EDQUOT. The owner's ruling (backlog
sweep 2026-11-07, T7): try the tmpfs, and once a write fails, divert every
later write to ~/.cache. Only the external-mpv backend writes strip files;
libmpv keeps them in memory.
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
import shutil
import sys
import tempfile
import unittest
from unittest import mock

sys.argv = [sys.argv[0]]

from PIL import Image  # noqa: E402

from jellyfin_mpv_shim.mpvtk import rawimage  # noqa: E402
from jellyfin_mpv_shim.mpvtk_browser import strips  # noqa: E402


@unittest.skipIf(sys.platform.startswith(("win", "darwin")),
                 "XDG only: rawimage.home_cache_dir() is None on Windows and "
                 "macOS by design, so there is no ~/.cache to divert to")
class QuotaDivertsStripsTest(unittest.TestCase):
    def setUp(self):
        root = tempfile.mkdtemp(prefix="jms-quota-")
        self.addCleanup(shutil.rmtree, root, True)
        self.tmpfs = os.path.join(root, "tmpfs")
        self.home_cache = os.path.join(root, "cache")
        os.makedirs(self.tmpfs)
        os.makedirs(self.home_cache)
        env = mock.patch.dict(os.environ,
                              {"XDG_CACHE_HOME": self.home_cache})
        env.start()
        self.addCleanup(env.stop)
        self.attempts = []
        real = rawimage.write_bgra

        def write(img, path):
            self.attempts.append(path)
            if path.startswith(self.tmpfs):
                raise OSError(errno.EDQUOT, "Disk quota exceeded", path)
            return real(img, path)

        p = mock.patch.object(strips, "write_bgra", write)
        p.start()
        self.addCleanup(p.stop)

    def test_every_strip_after_a_quota_error_goes_to_the_home_cache(self):
        store = strips.StripStore(cache_dir=self.tmpfs)
        img = Image.new("RGBA", (4, 4), (255, 0, 0, 255))
        srcs = [store._store(img)[0] for _ in range(3)]
        for src in srcs:
            self.assertTrue(src.startswith(self.home_cache), src)
            self.assertTrue(os.path.exists(src), src)
        tried_tmpfs = [p for p in self.attempts if p.startswith(self.tmpfs)]
        self.assertEqual(1, len(tried_tmpfs),
                         "the tmpfs was retried after it refused a write")

    def test_a_different_error_is_not_swallowed(self):
        def broken(img, path):
            raise OSError(errno.EACCES, "Permission denied", path)

        store = strips.StripStore(cache_dir=self.tmpfs)
        img = Image.new("RGBA", (4, 4))
        with mock.patch.object(strips, "write_bgra", broken):
            with self.assertRaises(OSError):
                store._store(img)


if __name__ == "__main__":
    unittest.main()
