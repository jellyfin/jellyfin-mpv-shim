"""The Flatpak's screen inhibit: one portal request, held while a video plays.

The fake bus models the two facts measured against the real portal, or these
tests would pass on a portal that does not exist: ``inhibit()`` returns a
handle even when the request is refused (nothing becomes live), and
``close()`` on a handle that is not live raises.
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
import shutil
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

from jellyfin_mpv_shim import screen_inhibit
from jellyfin_mpv_shim.screen_inhibit import Inhibitor, wanted
from tests.integration._harness import Journal

PLAYING = {"stopped": False, "paused": False, "is_audio": False}
PAUSED = dict(PLAYING, paused=True)
STOPPED = dict(PLAYING, stopped=True)


class FakeBus:
    """A portal: ``refuse`` returns a handle with nothing behind it (what the
    real one does when the screensaver says no), ``fail`` raises from
    Inhibit, ``gate`` parks Inhibit until it is set."""

    UNIQUE = ":1.189235"

    def __init__(self, journal):
        self.journal = journal
        self.live = set()
        self.refuse = False
        self.fail = None
        self.gate = None
        self.inhibits = []
        self.disconnected = False

    def predict(self, token):
        return ("/org/freedesktop/portal/desktop/request/%s/%s"
                % (self.UNIQUE.lstrip(":").replace(".", "_"), token))

    def inhibit(self, token, reason):
        self.journal.record("bus", "inhibit", token)
        self.inhibits.append((token, reason))
        if self.gate is not None:
            self.gate.wait(5)
        if self.fail is not None:
            raise self.fail
        handle = self.predict(token)
        if not self.refuse:
            self.live.add(handle)
        return handle

    def close(self, handle, timeout_ms=None):
        self.journal.record("bus", "close", handle)
        if handle not in self.live:
            raise RuntimeError("Object does not exist at path %s" % handle)
        self.live.discard(handle)

    def disconnect(self):
        self.disconnected = True
        self.live.clear()


class _Case(unittest.TestCase):
    def setUp(self):
        self.journal = Journal()
        self.bus = FakeBus(self.journal)
        self.inh = Inhibitor(self.bus)
        self.addCleanup(self.inh.relay.stop)

    def push(self, payload):
        """What `_deliver_playstate` hands over, then wait for the relay."""
        self.inh.publish(wanted(payload))
        self.assertTrue(self.inh.relay.flush(5))


class TheCountNeverWalksTest(_Case):
    """Test 1: the property over many steps. The 5 s tick re-delivers the
    same state between edges, and a repeat must never re-request."""

    def test_five_cycles_with_repeats(self):
        edges = 0
        for _cycle in range(5):
            for state, held in ((PLAYING, 1), (PAUSED, 0), (PLAYING, 1),
                                (STOPPED, 0)):
                if held:
                    edges += 1
                for _tick in range(3):
                    self.push(state)
                    self.assertLessEqual(len(self.bus.live), 1)
                    self.assertEqual(held, len(self.bus.live))
        self.assertEqual(edges, len(self.bus.inhibits))

    def test_a_burst_queued_behind_a_slow_portal_holds_one(self):
        """Pause/resume pressed while the portal is still answering: every
        queued reconcile reads the latest wish, and the stale ones must be
        no-ops rather than second requests."""
        self.bus.gate = threading.Event()
        for want in (True, False, True, False, True):
            self.inh.publish(want)
        self.bus.gate.set()
        self.assertTrue(self.inh.relay.flush(5))
        self.assertEqual(1, len(self.bus.live))
        self.assertEqual(1, len(self.bus.inhibits))

    def test_order_and_fresh_tokens(self):
        """Test 2: a close never precedes its own inhibit; tokens are never
        reused."""
        self.push(PLAYING)
        self.push(STOPPED)
        self.push(PLAYING)
        first = self.bus.predict("jms1")
        self.journal.order("bus.inhibit:jms1", "bus.close:" + first,
                           "bus.inhibit:jms2")
        tokens = [t for t, _r in self.bus.inhibits]
        self.assertEqual(len(tokens), len(set(tokens)))


class TheRuleTest(unittest.TestCase):
    """Test 4: one row per line of the plan's table."""

    def test_rows(self):
        rows = [
            (None, False),
            ({}, False),
            (PLAYING, True),
            (PAUSED, False),
            (STOPPED, False),
            (dict(PLAYING, is_audio=True), False),          # music, audiobook
            (dict(PLAYING, is_photo=True), True),           # a slideshow
        ]
        for payload, expected in rows:
            with self.subTest(payload=payload):
                self.assertIs(expected, wanted(payload))


class FailuresTest(_Case):

    def test_an_inhibit_error_turns_it_off_for_the_session(self):
        """Test 6: one Close to the predicted handle, then silence."""
        self.bus.fail = RuntimeError("No such interface Inhibit")
        with self.assertLogs("screen_inhibit", "INFO") as logs:
            self.push(PLAYING)
        self.assertEqual(1, len(logs.output))
        self.journal.happened("bus.close:" + self.bus.predict("jms1"))
        self.bus.fail = None
        calls = len(self.journal.entries("bus"))
        for _ in range(10):
            self.push(PLAYING)
            self.push(STOPPED)
        self.assertEqual(calls, len(self.journal.entries("bus")))

    def test_a_silent_refusal_does_not_break_the_next_cycle(self):
        """Test 7: the Close of a request nothing honoured raises; nothing
        propagates."""
        self.bus.refuse = True
        self.push(PLAYING)
        self.push(STOPPED)
        self.journal.order("bus.inhibit:jms1", "bus.close")
        self.bus.refuse = False
        self.push(PLAYING)
        self.assertEqual(1, len(self.bus.live))
        self.push(STOPPED)
        self.assertEqual(0, len(self.bus.live))

    def test_publish_never_blocks(self):
        """Test 9: the portal parked mid-Inhibit; publish returns at once and
        a later stop is honoured once the bus answers."""
        self.bus.gate = threading.Event()
        started = time.monotonic()
        self.inh.publish(True)
        self.inh.publish(False)
        self.assertLess(time.monotonic() - started, 0.5)
        self.bus.gate.set()
        self.assertTrue(self.inh.relay.flush(5))
        self.assertEqual(0, len(self.bus.live))


class StopTest(_Case):

    def test_after_stop_nothing_is_held_and_nothing_retakes(self):
        """Test 8."""
        self.push(PLAYING)
        self.inh.stop()
        self.assertEqual(set(), self.bus.live)
        self.assertTrue(self.bus.disconnected)
        calls = len(self.journal.entries("bus"))
        self.inh.publish(True)
        time.sleep(0.1)
        self.assertEqual(calls, len(self.journal.entries("bus")))

    def test_stop_during_a_hung_inhibit_is_bounded(self):
        self.bus.gate = threading.Event()
        self.addCleanup(self.bus.gate.set)
        self.inh.publish(True)
        time.sleep(0.1)                  # the relay is now inside inhibit()
        started = time.monotonic()
        self.inh.stop()
        self.assertLess(time.monotonic() - started, 4.0)
        # The predicted handle was recorded before the call went out, so
        # the exit still had something to Close.
        self.journal.happened("bus.close:" + self.bus.predict("jms1"))


class _FakeVariant:
    def __init__(self, sig, value):
        self.sig, self.value = sig, value


class _FakeConn:
    def __init__(self):
        self.calls = []

    def get_unique_name(self):
        return ":1.189235"

    def call_sync(self, name, path, iface, method, params, reply, flags,
                  timeout, cancellable):
        self.calls.append((name, path, iface, method, params, timeout))

        class Reply:
            @staticmethod
            def unpack():
                return (path + "/reply",)
        return Reply()


class PortalAdapterTest(unittest.TestCase):

    def setUp(self):
        Gio = mock.MagicMock()
        GLib = mock.MagicMock()
        GLib.Variant = _FakeVariant
        self.conn = _FakeConn()
        Gio.DBusConnection.new_for_address_sync.return_value = self.conn
        self.bus = screen_inhibit._PortalBus(Gio, GLib)

    def test_flags_are_eight_and_the_reason_is_fixed(self):
        """Test 3. 12 (the cplugin's) is refused by the gtk backend."""
        self.bus.inhibit("jms1", screen_inhibit.REASON)
        _name, _path, iface, method, params, _t = self.conn.calls[0]
        self.assertEqual(("org.freedesktop.portal.Inhibit", "Inhibit"),
                         (iface, method))
        window, flags, options = params.value
        self.assertEqual("", window)
        self.assertEqual(8, flags)
        self.assertEqual("Playing video", options["reason"].value)
        self.assertEqual("jms1", options["handle_token"].value)

    def test_the_predicted_handle(self):
        """Test 5: the shape measured on the real portal, native and in the
        sandbox."""
        self.assertEqual(
            "/org/freedesktop/portal/desktop/request/1_189235/jms7",
            self.bus.predict("jms7"))

    def test_close_uses_the_request_interface(self):
        self.bus.close("/h", 1000)
        _name, path, iface, method, _params, timeout = self.conn.calls[0]
        self.assertEqual(("/h", "org.freedesktop.portal.Request", "Close",
                          1000), (path, iface, method, timeout))


class NativeAdapterTest(unittest.TestCase):
    """org.freedesktop.ScreenSaver: named, and the cookie is the handle."""

    def setUp(self):
        Gio = mock.MagicMock()
        GLib = mock.MagicMock()
        GLib.Variant = _FakeVariant
        self.conn = _FakeConn()
        Gio.DBusConnection.new_for_address_sync.return_value = self.conn
        self.bus = screen_inhibit._FdoBus(Gio, GLib)

    def test_inhibit_names_the_app(self):
        self.assertIsNone(self.bus.predict("jms1"))
        self.bus.inhibit("jms1", screen_inhibit.REASON)
        name, path, iface, method, params, _t = self.conn.calls[0]
        self.assertEqual(("org.freedesktop.ScreenSaver",
                          "/org/freedesktop/ScreenSaver",
                          "org.freedesktop.ScreenSaver", "Inhibit"),
                         (name, path, iface, method))
        # An empty name is refused (measured), so it must never be "".
        self.assertEqual(("jellyfin-mpv-shim", "Playing video"),
                         params.value)

    def test_uninhibit_takes_the_cookie(self):
        self.bus.close(42)
        _name, _path, _iface, method, params, _t = self.conn.calls[0]
        self.assertEqual(("UnInhibit", (42,)), (method, params.value))

    def test_a_failed_native_inhibit_closes_nothing(self):
        """No prediction natively: nothing to Close, and off."""
        journal = Journal()
        bus = FakeBus(journal)
        bus.predict = lambda token: None
        bus.fail = RuntimeError("ServiceUnknown")
        inh = Inhibitor(bus)
        self.addCleanup(inh.relay.stop)
        with self.assertLogs("screen_inhibit", "INFO"):
            inh.publish(True)
            self.assertTrue(inh.relay.flush(5))
        journal.never("bus.close")


class StartGateTest(unittest.TestCase):
    """Test 10 and the config key (Q11)."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.marker = os.path.join(self.tmp, ".flatpak-info")
        open(self.marker, "wb").close()
        self.addCleanup(screen_inhibit.stop)

    def start(self, platform="linux", marker=None, key=True, gi=True):
        """``(started, portal load, native load)``."""
        from jellyfin_mpv_shim import hostinfo
        from jellyfin_mpv_shim.conf import settings

        portal = mock.MagicMock(return_value=FakeBus(Journal()))
        native = mock.MagicMock(return_value=FakeBus(Journal()))
        modules = {} if gi else {"gi": None}
        with mock.patch.object(screen_inhibit.sys, "platform", platform), \
                mock.patch.object(hostinfo, "FLATPAK_MARKER",
                                  marker or self.marker), \
                mock.patch.object(settings, "inhibit_screensaver", key), \
                mock.patch.dict(sys.modules, modules):
            if gi:
                with mock.patch.object(screen_inhibit._PortalBus, "load",
                                       portal), \
                        mock.patch.object(screen_inhibit._FdoBus, "load",
                                          native):
                    return screen_inhibit.start(), portal, native
            return screen_inhibit.start(), portal, native

    def test_in_the_flatpak_it_uses_the_portal(self):
        ok, portal, native = self.start()
        self.assertTrue(ok)
        self.assertTrue(screen_inhibit.running())
        portal.assert_called_once()
        native.assert_not_called()

    def test_outside_the_flatpak_it_names_itself(self):
        """The portal does nothing unsandboxed (an empty app id, refused)."""
        ok, portal, native = self.start(
            marker=os.path.join(self.tmp, "absent"))
        self.assertTrue(ok)
        native.assert_called_once()
        portal.assert_not_called()

    def test_off_linux(self):
        ok, portal, native = self.start(platform="win32")
        self.assertFalse(ok)
        portal.assert_not_called()
        native.assert_not_called()

    def test_the_key_turns_it_off_before_any_bus(self):
        ok, portal, native = self.start(key=False)
        self.assertFalse(ok)
        portal.assert_not_called()
        native.assert_not_called()
        self.assertFalse(screen_inhibit.running())

    def test_without_pygobject(self):
        with self.assertLogs("screen_inhibit", "INFO"):
            ok, _portal, _native = self.start(gi=False)
        self.assertFalse(ok)
        screen_inhibit.publish(PLAYING)          # a no-op, not an error


class ImportHygieneTest(unittest.TestCase):
    """Test 11: importing it loads neither the player, a backend, nor gi."""

    def test_imports(self):
        import subprocess

        code = ("import sys; sys.argv=[sys.argv[0]];"
                "import jellyfin_mpv_shim.screen_inhibit;"
                "bad=[m for m in ('jellyfin_mpv_shim.player','mpv',"
                "'python_mpv_jsonipc','gi') if m in sys.modules];"
                "print(','.join(bad))")
        out = subprocess.run([sys.executable, "-c", code],
                             capture_output=True, text=True, timeout=120,
                             cwd=os.path.dirname(os.path.dirname(
                                 os.path.abspath(__file__))))
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual("", out.stdout.strip())


if __name__ == "__main__":
    unittest.main()
