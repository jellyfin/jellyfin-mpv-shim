"""The e2e harness's app-log fault report (tests/e2e/_app.py), report-only
for now: which lines count, and that each launch is read exactly once."""

# Run as a script, this is what puts the repo root on sys.path -- without
# it `jellyfin_mpv_shim` resolves to whatever is pip-installed. A no-op
# under `discover`; tests/test_module_paths.py is the guard.
if __name__ == "__main__":
    import os
    import sys

    sys.path.insert(0, os.path.dirname(
        os.path.dirname(os.path.abspath(__file__))))

import importlib.util
import json
import os
import tempfile
import unittest
from unittest import mock

# By file path, as tests/test_e2e_relay.py does and for the same reason.
_spec = importlib.util.spec_from_file_location(
    "_e2e_app", os.path.join(os.path.dirname(os.path.abspath(__file__)),
                             "e2e", "_app.py"))
_app = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_app)

LOG = """\
2026-12-19 20:01:11,102 [ WARNING] sync.manager: Not backing up an empty catalog.
2026-12-19 20:01:12,000 [   ERROR] JELLYFIN.connection_manager: connect failed
2026-12-19 20:01:13,000 [   ERROR] mpvtk.app: mpvtk handler for click failed
2026-12-19 20:01:14,000 [ WARNING] mpvtk_browser.async_runner: async work failed
2026-12-19 20:01:15,000 [ WARNING] sync.manager: Remove Download matched nothing: item_id=x
2026-12-19 20:01:16,000 [   ERROR] player: expected by this test
"""


class WhichLinesAreFaultsTest(unittest.TestCase):

    def test_app_errors_and_swallowed_failures_count_the_apiclient_does_not(self):
        found = _app.app_errors(LOG)
        self.assertEqual(
            [line.split("] ", 1)[1].split(":", 1)[0] for line in found],
            ["mpvtk.app", "mpvtk_browser.async_runner", "sync.manager",
             "player"])

    def test_an_allowed_line_is_left_out(self):
        found = _app.app_errors(LOG, [r"expected by this test"])
        self.assertFalse([f for f in found if "expected" in f])
        self.assertEqual(len(found), 3)


class EachLaunchIsReadOnceTest(unittest.TestCase):

    def test_a_launch_is_reported_once_however_it_ends(self):
        with tempfile.TemporaryDirectory() as d:
            with open(os.path.join(d, "log.txt"), "w", encoding="utf-8") as fh:
                fh.write(LOG)
            report = os.path.join(d, "report.tsv")
            app = _app.App(config_dir=d)
            app._log_unread = True       # what start() sets
            app._test = "T.test_x"
            with mock.patch.dict(os.environ,
                                 {"JMS_E2E_APP_ERRORS": report}), \
                    mock.patch("sys.stderr"):
                app.kill()               # quit() then close() reads twice
                app.kill()
            with open(report, encoding="utf-8") as fh:
                rows = fh.read().splitlines()
            self.assertEqual(len(rows), 4)
            self.assertTrue(all(r.startswith("T.test_x\t") for r in rows))



_rspec = importlib.util.spec_from_file_location(
    "_e2e_run", os.path.join(os.path.dirname(os.path.abspath(__file__)),
                             "e2e", "run_e2e.py"))
_run = importlib.util.module_from_spec(_rspec)
_rspec.loader.exec_module(_run)


class ClickableCensusTest(unittest.TestCase):
    """Report only: which clickable controls the run drew and never
    pressed, by pattern."""

    def test_only_drawn_clickables_count_as_seen(self):
        saved = {k: set(v) for k, v in _app._CENSUS.items()}
        self.addCleanup(_app._CENSUS.update, saved)
        _app._CENSUS["seen"].clear()
        _app._census_saw({"nodes": [
            {"id": "sv-rm-0", "click": True, "vis": True},
            {"id": "sv-rm-1", "click": True, "vis": False},
            {"id": "title", "vis": True},
            {"text": "no id", "click": True, "vis": True}]})
        self.assertEqual({"sv-rm-0"}, _app._CENSUS["seen"])

    def test_never_pressed_is_seen_less_pressed_by_pattern(self):
        tile = "grid-0-" + "a" * 32
        lines = [json.dumps({"seen": ["sv-rm-0", "sv-rm-1", tile, "pe-delete"],
                             "pressed": ["sv-rm-1"]}),
                 json.dumps({"seen": [], "pressed": ["grid-0-" + "b" * 32]})]
        seen, pressed, never = _run.census(lines)
        self.assertEqual({"sv-rm-#", "grid-#-{id}", "pe-delete"}, seen)
        self.assertEqual(["pe-delete"], never)


if __name__ == "__main__":
    unittest.main()
