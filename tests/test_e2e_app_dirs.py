"""The e2e harness removes the config dirs it creates, relaunches included.

Ownership used to follow the App object, so a test that relaunched on its
own dir (`_flows.relaunch` and nine direct sites) closed a non-owning App
at the end and the dir stayed. test_store_safety leaves a 1 GiB big.bin in
its; on a RAM-backed /tmp those filled the Kubuntu VM until the OOM killer
took the desktop.
"""

# Run as a script, this is what puts the repo root on sys.path -- without
# it `jellyfin_mpv_shim` resolves to whatever is pip-installed. A no-op
# under `discover`; tests/test_module_paths.py is the guard.
if __name__ == "__main__":
    import os
    import sys

    sys.path.insert(0, os.path.dirname(
        os.path.dirname(os.path.abspath(__file__))))

import importlib.util
import os
import shutil
import tempfile
import unittest
from unittest import mock

# By file path, for the reason test_e2e_relay gives.
_spec = importlib.util.spec_from_file_location(
    "_e2e_app", os.path.join(os.path.dirname(os.path.abspath(__file__)),
                             "e2e", "_app.py"))
_app = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_app)


class ConfigDirOwnershipTest(unittest.TestCase):
    def setUp(self):
        p = mock.patch.dict(os.environ)
        p.start()
        self.addCleanup(p.stop)
        os.environ.pop("JMS_E2E_KEEP_CONFIG", None)

    def test_a_relaunch_on_the_same_dir_removes_it(self):
        first = _app.App()
        self.addCleanup(shutil.rmtree, first.config_dir, True)
        again = _app.App(config_dir=first.config_dir)
        again.close()
        self.assertFalse(os.path.exists(first.config_dir))

    def test_a_dir_the_harness_did_not_make_is_left_alone(self):
        mine = tempfile.mkdtemp(prefix="jms-test-own-")
        self.addCleanup(shutil.rmtree, mine, True)
        _app.App(config_dir=mine).close()
        self.assertTrue(os.path.isdir(mine))

    def test_keep_config_still_keeps_it(self):
        os.environ["JMS_E2E_KEEP_CONFIG"] = "1"
        app = _app.App()
        self.addCleanup(shutil.rmtree, app.config_dir, True)
        _app.App(config_dir=app.config_dir).close()
        self.assertTrue(os.path.isdir(app.config_dir))


class FailedTestKeepsItsDirTest(unittest.TestCase):
    """A failed test's app dir (and its log.txt) stays for reading; a passing
    one's goes. Driven through a real inner TestCase, because what matters is
    the order unittest runs cleanups in against reporting the failure."""

    def setUp(self):
        p = mock.patch.dict(os.environ)
        p.start()
        self.addCleanup(p.stop)
        os.environ.pop("JMS_E2E_KEEP_CONFIG", None)

    def _run_inner(self, fail, relaunch=False, subtest=False, files=()):
        dirs = []

        class Inner(unittest.TestCase):
            def runTest(inner):
                app = _app.App()
                dirs.append(app.config_dir)
                inner.addCleanup(app.close)
                for rel, size in files:
                    path = os.path.join(app.config_dir, rel)
                    os.makedirs(os.path.dirname(path), exist_ok=True)
                    with open(path, "wb") as fh:
                        fh.truncate(size)       # sparse: size, not RAM
                if relaunch:
                    again = _app.App(config_dir=app.config_dir)
                    inner.addCleanup(again.close)
                if subtest:
                    with inner.subTest(case=1):
                        inner.assertTrue(not fail)
                else:
                    inner.assertTrue(not fail)

        result = unittest.TestResult()
        Inner().run(result)
        self.addCleanup(shutil.rmtree, dirs[0], True)
        self.assertEqual(result.wasSuccessful(), not fail)
        return dirs[0]

    def test_a_failed_test_keeps_its_dir(self):
        self.assertTrue(os.path.isdir(self._run_inner(fail=True)))

    def test_a_failed_subtest_keeps_its_dir(self):
        self.assertTrue(os.path.isdir(self._run_inner(fail=True, subtest=True)))

    def test_a_failed_relaunch_keeps_its_dir(self):
        self.assertTrue(os.path.isdir(self._run_inner(fail=True, relaunch=True)))

    def test_a_kept_dir_drops_its_big_files(self):
        # A RAM-backed /tmp is why (module docstring): test_store_safety
        # leaves a 1 GiB file, and a failed run would keep it.
        big = 11 * 1024 * 1024
        kept = self._run_inner(fail=True, files=(
            ("log.txt", big), ("app.stdout.txt", big), ("big.bin", big),
            (os.path.join("downloads", "film.mkv"), big)))
        # The logs stay whatever their size: they are what the dir is kept
        # for (the owner's pick: "Keeps logs, config, catalog DBs").
        self.assertTrue(os.path.isfile(os.path.join(kept, "log.txt")))
        self.assertTrue(os.path.isfile(os.path.join(kept, "app.stdout.txt")))
        self.assertFalse(os.path.exists(os.path.join(kept, "big.bin")))
        self.assertFalse(os.path.exists(
            os.path.join(kept, "downloads", "film.mkv")))

    def test_a_passing_test_still_removes_it(self):
        for _ in range(3):      # an earlier failure must not keep later dirs
            self._run_inner(fail=True)
            self.assertFalse(os.path.isdir(self._run_inner(fail=False)))


if __name__ == "__main__":
    unittest.main()
