"""#887 on a real server with one tuner: a channel cast over another frees
the tuner for it.

Its own module because it starts the app: `test_live_tv` is in the
displayless contract tier, where the app's window cannot open.
"""

import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _e2e  # noqa: E402

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(
    os.path.abspath(__file__))))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)


#: A server whose only tuner is one (`stdjflib serve|container <library>
#: --live-tv --tuner-count 1`), on a port of its own: the main server's Live
#: TV tests hold two channels at once.
ONE_TUNER = (os.environ.get("JMS_E2E_SERVER_ONE_TUNER") or "").rstrip("/")


class OneTunerReplaceTest(unittest.TestCase):
    """#887: a channel played over another used to send no stop and never
    close its stream, so the server held the tuner and, on a one-tuner box,
    the next channel failed. Each channel is cast to the app over the one
    before it, A -> B -> C -> A, and after each the tuner holds exactly one
    stream."""

    def setUp(self):
        if not ONE_TUNER:
            raise unittest.SkipTest(
                "set JMS_E2E_SERVER_ONE_TUNER to a server with one tuner "
                "(`stdjflib container <library> --live-tv --tuner-count 1 "
                "--port 8098`); the release gate must not skip this")
        import _app
        import _flows
        import _relay
        from urllib.parse import urlsplit
        from urllib.request import urlopen

        admin = _e2e.Session("qa-admin", address=ONE_TUNER)
        self.addCleanup(admin.stop)
        hosts = (admin._request("/System/Configuration/livetv") or {}).get(
            "TunerHosts") or []
        self.assertTrue(hosts, "the one-tuner server has no tuner")
        # The fake tuner runs beside the server; the address the server
        # dials it at is the server's own view, not this machine's.
        tuner = "http://%s:%d/status.json" % (
            urlsplit(ONE_TUNER).hostname, urlsplit(hosts[0]["Url"]).port)
        self.status = lambda: [s for s in json.loads(urlopen(
            tuner, timeout=5).read())
            .get("active") or [] if s.get("viewers")]
        try:
            idle = self.status()
        except OSError:
            # Not reachable from here: the QA harness binds it to the
            # server's loopback, out of the Windows VM's reach. The test
            # still fails on #887 -- with one tuner, the next channel
            # cannot start while a leaked stream holds it -- but cannot
            # say which stream the tuner holds.
            self.status = None
            idle = []

        # A stream left over from an earlier run holds the one tuner for as
        # long as the server is up -- which is #887 itself, so a run on a
        # build without the fix leaves the server unusable for the next.
        self.assertEqual([], idle,
                         "the tuner is already held, by a stream an earlier "
                         "run leaked; restart the one-tuner server")
        upstream = urlsplit(ONE_TUNER)
        self.relay = _relay.Relay((upstream.hostname, upstream.port or 80))
        self.addCleanup(self.relay.close)
        self.app = _app.App(backend=os.environ.get("JMS_TEST_BACKEND",
                                                   "libmpv"))
        self.addCleanup(self.app.close)
        self.app.start()
        _flows.login(self.app, self.relay)
        self.session = _e2e.Session(address=ONE_TUNER)
        self.addCleanup(self.session.stop)

    def cast(self, item_id):
        from jellyfin_mpv_shim.constants import USER_APP_NAME

        with open(os.path.join(self.app.config_dir, "users.json"),
                  encoding="utf-8") as f:
            users = json.load(f)
        device = next(u for u in users["users"]
                      if u["id"] == users["active"])["device_id"]
        mine = [s for s in self.session._request("/Sessions") or []
                if s.get("Client") == USER_APP_NAME
                and s.get("DeviceId") == device]
        self.assertEqual(1, len(mine), "the app's session on the server")
        self.session._request(
            "/Sessions/%s/Playing?playCommand=PlayNow&itemIds=%s"
            % (mine[0]["Id"], item_id), method="POST")

    def test_each_channel_frees_the_tuner_for_the_next(self):
        channels = (self.session._request(
            "/LiveTv/Channels?UserId=%s&Limit=3" % self.session.user_id)
            or {}).get("Items") or []
        self.assertEqual(3, len(channels), "three channels to tune")
        held = []
        for channel in channels + channels[:1]:
            was = self.app.prop("path")
            self.cast(channel["Id"])
            self.assertTrue(_e2e.wait_for(
                lambda: self.app.prop("path") not in (None, was)
                and (self.app.prop("time-pos") or 0) > 1, timeout=60),
                "%s did not start over the channel before it"
                % channel.get("Name"))
            if self.status is None:
                continue
            self.assertTrue(_e2e.wait_for(
                lambda: len(self.status()) == 1, timeout=20),
                "the tuner holds %r after %s" % (self.status(),
                                                 channel.get("Name")))
            held.append(self.status()[0]["channel"])
        if held:
            self.assertEqual(held[0], held[-1], "A again is A's stream")
            self.assertEqual(3, len(set(held[:3])), held)
        self.assertEqual(0, self.app.quit(timeout=30))


if __name__ == "__main__":
    unittest.main()
