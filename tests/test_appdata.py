"""The AppStream metainfo passes the checks Flathub's builder runs.

AppStream 1.2.0 (Flathub's builder from 2026-11) rejects a component with
two identical ``<launchable type="desktop-id">`` entries:
``missing-launchable-desktop-file`` and ``filters-but-no-output`` at
``appstreamcli compose``, which failed Flathub PR #86's test build on both
arches. Older AppStream accepted it, so nothing here noticed for 2.5 years.
"""

# Run as a script, this is what puts the repo root on sys.path -- without
# it `jellyfin_mpv_shim` resolves to whatever is pip-installed. A no-op
# under `discover`; tests/test_module_paths.py is the guard.
if __name__ == "__main__":
    import os
    import sys

    sys.path.insert(0, os.path.dirname(
        os.path.dirname(os.path.abspath(__file__))))

import os
import unittest
import xml.etree.ElementTree as ET

APPDATA = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "jellyfin_mpv_shim", "integration",
    "com.github.iwalton3.jellyfin-mpv-shim.appdata.xml")


class LaunchableTest(unittest.TestCase):
    def test_exactly_one_desktop_launchable(self):
        root = ET.parse(APPDATA).getroot()
        got = [e.text for e in root.findall("launchable")
               if e.get("type") == "desktop-id"]
        self.assertEqual(got, ["com.github.iwalton3.jellyfin-mpv-shim.desktop"])


if __name__ == "__main__":
    unittest.main()
