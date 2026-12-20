"""Keep the screen awake while a video plays, on Linux.

Inside the Flatpak through the desktop portal; natively through
org.freedesktop.ScreenSaver, because unsandboxed the portal passes an empty
app id, which the screensaver measured here refuses, so a native portal
request is a silent no-op (docs/packaging.md section 3, "Screen inhibit").

Shaped like `mpris`: a core that takes a bus object (`Inhibitor`), two small
Gio adapters (`_PortalBus`, `_FdoBus`), and module-level `start()` /
`publish()` / `stop()`. It imports neither `player` nor an mpv backend.

Two measured facts the portal design rests on:

- **A returned handle is not an inhibit.** The portal completes the call
  before the screensaver answers, so a refusal is invisible. There is no
  "refused" branch, only "requested", and the log never says "inhibited".
- **The handle can be predicted** from the connection's unique name and the
  token, so it is recorded before the call is sent: a call that times out
  still leaves something to Close.
"""

import logging
import sys
import threading

from . import hostinfo
from .serial_relay import SerialRelay

log = logging.getLogger("screen_inhibit")

#: Untranslated, like the mpv cplugin's: it is read by the desktop, not shown.
REASON = "Playing video"
#: Idle only. The gtk and xapp portal backends reject any other bit
#: ("Inhibiting other than idle not supported"), so copying the cplugin's 12
#: would fail on exactly the desktops this is for.
IDLE = 8

PORTAL = "org.freedesktop.portal.Desktop"
PORTAL_PATH = "/org/freedesktop/portal/desktop"


def wanted(payload):
    """The one place the rule lives: a video (or a running slideshow) that
    is playing, not paused and not stopped. Audio never -- mpv's own inhibit
    is untouched by this. A payload's ``paused`` is mpv's ``pause``, which a
    cache stall does not set, so buffering stays held."""
    return (bool(payload) and not payload.get("stopped")
            and not payload.get("paused") and not payload.get("is_audio"))


class Inhibitor:
    """At most one outstanding request, reconciled on its own thread.

    ``publish`` only records the wish and, on a change, queues a reconcile:
    it never blocks and never touches the bus, because it is called on the
    playstate relay, which also feeds the now-playing bar. The reconcile
    reads the *current* wish, so a stale queue entry is a no-op.
    """

    def __init__(self, bus):
        self._bus = bus
        self._lock = threading.Lock()
        self._want = False
        self._queued = False
        self._handle = None
        self._serial = 0
        self._off = False
        self._stopped = False
        self.relay = SerialRelay(self._reconcile, "screen-inhibit")

    def publish(self, want):
        with self._lock:
            if self._stopped or self._off or want == self._want:
                return
            self._want = want
        self.relay()

    def _reconcile(self):
        with self._lock:
            if self._stopped or self._off:
                return
            want = self._want
        if want and self._handle is None:
            self._request()
        elif not want and self._handle is not None:
            self._close()

    def _request(self):
        self._serial += 1
        token = "jms%d" % self._serial
        try:
            self._handle = self._bus.predict(token)
            got = self._bus.inhibit(token, REASON)
        except Exception as exc:
            # One rule for a missing portal, a backend with no Inhibit and
            # a timeout: off until restart.
            with self._lock:
                self._off = True
            log.info("Screen inhibit is off for this session: %s", exc)
            self._close()
            return
        if got is not None:
            self._handle = got
        log.debug("Screen inhibit requested (%s).", self._handle)

    def _close(self, timeout_ms=None):
        handle, self._handle = self._handle, None
        if handle is None:
            return
        try:
            self._bus.close(handle, timeout_ms)
        except Exception:
            # Expected: Close on a request the backend dropped answers
            # "Object does not exist".
            log.debug("Screen inhibit close failed", exc_info=True)

    def stop(self):
        """The app's exit. Bounded: 2 s for the relay, 1 s for the Close.
        A delivery still queued on the playstate relay must not retake, so
        the latch goes first."""
        with self._lock:
            self._stopped = True
        self.relay.stop(2.0)
        self._close(timeout_ms=1000)
        try:
            self._bus.disconnect()
        except Exception:
            log.debug("Screen inhibit disconnect failed", exc_info=True)


class _PortalBus:
    """org.freedesktop.portal.Inhibit over a private session connection.

    Private, not `Gio.bus_get_sync`'s shared one: that has exit_on_close set,
    which would kill the app when the session bus goes away. Opened lazily on
    the inhibitor's thread, so startup never waits on the bus. Closing it is
    also the backstop: the portal closes every request of a sender that
    leaves the bus."""

    TIMEOUT_MS = 10000

    def __init__(self, Gio, GLib):
        self.Gio, self.GLib = Gio, GLib
        self._conn = None

    @classmethod
    def load(cls):
        import gi

        gi.require_version("Gio", "2.0")
        from gi.repository import Gio, GLib

        return cls(Gio, GLib)

    def _connection(self):
        if self._conn is None:
            Gio = self.Gio
            address = Gio.dbus_address_get_for_bus_sync(Gio.BusType.SESSION,
                                                        None)
            self._conn = Gio.DBusConnection.new_for_address_sync(
                address,
                Gio.DBusConnectionFlags.AUTHENTICATION_CLIENT
                | Gio.DBusConnectionFlags.MESSAGE_BUS_CONNECTION,
                None, None)
        return self._conn

    def predict(self, token):
        unique = self._connection().get_unique_name()
        return "%s/request/%s/%s" % (PORTAL_PATH,
                                     unique.lstrip(":").replace(".", "_"),
                                     token)

    def inhibit(self, token, reason):
        GLib = self.GLib
        options = {"reason": GLib.Variant("s", reason),
                   "handle_token": GLib.Variant("s", token)}
        reply = self._connection().call_sync(
            PORTAL, PORTAL_PATH, "org.freedesktop.portal.Inhibit", "Inhibit",
            GLib.Variant("(sua{sv})", ("", IDLE, options)),
            GLib.VariantType.new("(o)"), self.Gio.DBusCallFlags.NONE,
            self.TIMEOUT_MS, None)
        return reply.unpack()[0]

    def close(self, handle, timeout_ms=None):
        self._connection().call_sync(
            PORTAL, handle, "org.freedesktop.portal.Request", "Close", None,
            None, self.Gio.DBusCallFlags.NONE, timeout_ms or self.TIMEOUT_MS,
            None)

    def disconnect(self):
        if self._conn is not None:
            self._conn.close_sync(None)


class _FdoBus(_PortalBus):
    """Native installs: org.freedesktop.ScreenSaver directly, named. The
    portal is no use unsandboxed (an empty app id, refused), and this name is
    reachable with no permission. The cookie comes back in the reply, so
    there is nothing to predict; the screensaver drops a sender's cookies
    when it leaves the bus."""

    NAME = "org.freedesktop.ScreenSaver"
    OBJECT = "/org/freedesktop/ScreenSaver"

    def predict(self, token):
        return None

    def inhibit(self, token, reason):
        reply = self._connection().call_sync(
            self.NAME, self.OBJECT, self.NAME,
            "Inhibit", self.GLib.Variant("(ss)", ("jellyfin-mpv-shim", reason)),
            self.GLib.VariantType.new("(u)"), self.Gio.DBusCallFlags.NONE,
            self.TIMEOUT_MS, None)
        return reply.unpack()[0]

    def close(self, cookie, timeout_ms=None):
        self._connection().call_sync(
            self.NAME, self.OBJECT, self.NAME,
            "UnInhibit", self.GLib.Variant("(u)", (cookie,)), None,
            self.Gio.DBusCallFlags.NONE, timeout_ms or self.TIMEOUT_MS, None)


_inhibitor = None


def start():
    """Whether screen inhibit is running. Gates itself: Linux,
    ``inhibit_screensaver`` on, and PyGObject importable. The portal inside
    the Flatpak, org.freedesktop.ScreenSaver outside it."""
    global _inhibitor
    if not sys.platform.startswith("linux"):
        return False
    from .conf import settings

    if not settings.inhibit_screensaver:
        return False
    try:
        bus = (_PortalBus if hostinfo.is_flatpak() else _FdoBus).load()
    except (ImportError, ValueError) as exc:
        log.info("Screen inhibit is off: PyGObject is unavailable (%s).", exc)
        return False
    _inhibitor = Inhibitor(bus)
    return True


def running():
    return _inhibitor is not None


def publish(payload):
    """Hand the latest playstate over. Never blocks."""
    inhibitor = _inhibitor
    if inhibitor is not None:
        inhibitor.publish(wanted(payload))


def stop():
    global _inhibitor
    inhibitor, _inhibitor = _inhibitor, None
    if inhibitor is not None:
        inhibitor.stop()
