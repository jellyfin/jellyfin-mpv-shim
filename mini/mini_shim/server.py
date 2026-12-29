"""Everything that talks to Jellyfin, except the media mpv fetches.

Security rules kept here:
  * certificates are always checked;
  * redirects are never followed, so the token cannot be sent to another host;
  * the token travels in a header, never in a URL.
"""

import json
import logging
import re
import ssl
import threading
import time
from urllib.parse import parse_qsl, quote, urlencode, urlsplit, urlunsplit

import certifi
import requests
import websocket

from . import APP_NAME, VERSION

log = logging.getLogger("mini_shim.server")


class ServerError(Exception):
    """A request failed. The message never contains the token."""

    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


def clean_address(text):
    """The server address in one standard form, or ValueError."""
    text = text.strip()
    if "://" not in text:
        text = "https://" + text
    parts = urlsplit(text)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ValueError("The address must look like https://jellyfin.example.com")
    if parts.username is not None or parts.query or parts.fragment:
        raise ValueError("The address must not contain a login, '?' or '#'")
    parts.port  # raises ValueError on a bad port
    return urlunsplit((parts.scheme, parts.netloc, parts.path.rstrip("/"), "", ""))


class Server:
    def __init__(self, address, device_id, device_name, token="", user_id="",
                 ca_file=""):
        if token and not re.fullmatch(r"[\w-]+", token, re.ASCII):
            raise ValueError("The saved token is malformed; log in again.")
        self.address = clean_address(address)
        self.device_id = device_id
        self.device_name = device_name
        self.token = token
        self.user_id = user_id
        self.ca_file = ca_file or certifi.where()
        self.http = requests.Session()
        # Ignore ~/.netrc, which would replace our Authorization header, and
        # environment variables that change which certificates are trusted.
        self.http.trust_env = False

    # --- requests -----------------------------------------------------------

    def auth_header(self):
        fields = {"Client": APP_NAME, "Device": self.device_name,
                  "DeviceId": self.device_id, "Version": VERSION}
        if self.token:
            fields["Token"] = self.token
        return "MediaBrowser " + ", ".join(
            f'{k}="{quote(v, safe=" ")}"' for k, v in fields.items())

    def request(self, method, path, params=None, body=None, timeout=15):
        try:
            r = self.http.request(
                method, self.url(path), params=params, json=body,
                headers={"Authorization": self.auth_header()},
                timeout=timeout, verify=self.ca_file, allow_redirects=False)
        except requests.exceptions.SSLError as e:
            raise ServerError(f"The server's certificate was not accepted: {e}")
        except requests.RequestException as e:
            raise ServerError(f"Could not reach the server: {e}")
        if r.is_redirect:
            raise ServerError(
                "The server redirects to another address, which is not followed. "
                f"Log in with the final address instead: {r.headers['Location']}",
                r.status_code)
        if not r.ok:
            raise ServerError(f"{method} {path} failed: HTTP {r.status_code}",
                              r.status_code)
        try:
            return r.json() if r.content else None
        except ValueError:
            raise ServerError(f"{method} {path} did not return JSON")

    def url(self, path):
        """A URL on our server. Refuses anything that could be another host."""
        if not path.startswith("/") or path.startswith("//"):
            raise ServerError("The server sent an address that is not its own")
        return self.address + path

    def media_url(self, path):
        """Like url(), with any token the server put in the query removed."""
        parts = urlsplit(self.url(path))
        query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
                 if k.lower() not in ("apikey", "api_key")]
        return urlunsplit(parts._replace(query=urlencode(query)))

    def explain_media_failure(self, url):
        """Why mpv may have failed to open one of our media URLs."""
        try:
            with self.http.get(
                    url, headers={"Authorization": self.auth_header()}, timeout=15,
                    verify=self.ca_file, allow_redirects=False, stream=True) as r:
                if r.is_redirect:
                    return "the server redirects media elsewhere, which is not followed"
                if r.status_code in (401, 403):
                    return (f"HTTP {r.status_code}: the server refused the login header "
                            "for media (it is never put in the URL instead)")
                return f"the server answered HTTP {r.status_code}"
        except requests.RequestException as e:
            return str(e)

    # --- account ------------------------------------------------------------

    def login(self, username, password):
        info = self.request("POST", "/Users/AuthenticateByName",
                            body={"Username": username, "Pw": password})
        self.token, self.user_id = info["AccessToken"], info["User"]["Id"]

    def logout(self):
        self.request("POST", "/Sessions/Logout")

    # --- playback -----------------------------------------------------------

    def item(self, item_id):
        found = self.request("GET", "/Items", {"userId": self.user_id, "ids": item_id})
        if not found or not found.get("Items"):
            raise ServerError("That item does not exist or you may not see it")
        return found["Items"][0]

    def playback_info(self, item_id, audio, subtitle, source_id, bitrate, transcode):
        body = {
            "UserId": self.user_id,
            "MediaSourceId": source_id,  # audio/subtitle are ignored without it
            "AudioStreamIndex": audio,
            "SubtitleStreamIndex": subtitle,
            "MaxStreamingBitrate": bitrate,
            "EnableDirectPlay": not transcode,
            "EnableDirectStream": not transcode,
            "AutoOpenLiveStream": True,
            "DeviceProfile": device_profile(bitrate, transcode),
        }
        body = {k: v for k, v in body.items() if v is not None}
        return self.request("POST", f"/Items/{item_id}/PlaybackInfo", body=body,
                            timeout=60)

    def report(self, event, body):
        """event: "" (started), "/Progress" or "/Stopped"."""
        self.request("POST", "/Sessions/Playing" + event, body=body, timeout=10)

    def stop_transcode(self, session_id):
        self.request("DELETE", "/Videos/ActiveEncodings",
                     {"deviceId": self.device_id, "playSessionId": session_id})


def device_profile(bitrate, transcode):
    embedded = ["srt", "subrip", "ass", "ssa", "vtt", "webvtt", "mov_text", "sub",
                "smi", "pgssub", "pgs", "dvdsub", "dvbsub"]
    external = ["srt", "ass", "ssa", "vtt", "sub", "smi", "pgssub"]
    return {
        "Name": APP_NAME,
        "MaxStreamingBitrate": bitrate,
        "MaxStaticBitrate": bitrate,
        # No container or codec listed means "plays anything", which mpv does.
        "DirectPlayProfiles": [] if transcode else [{"Type": "Video"}, {"Type": "Audio"}],
        "TranscodingProfiles": [
            {"Type": "Video", "Container": "ts", "Protocol": "hls",
             "VideoCodec": "h264", "AudioCodec": "aac,ac3,mp3",
             "MaxAudioChannels": "8"},
            {"Type": "Audio", "Container": "mp3", "Protocol": "http",
             "AudioCodec": "mp3"},
        ],
        "SubtitleProfiles": [{"Format": f, "Method": "Embed"} for f in embedded]
        + [{"Format": f, "Method": "External"} for f in external],
    }


CAPABILITIES = {
    "PlayableMediaTypes": ["Video", "Audio"],
    "SupportsMediaControl": True,
    "SupportsPersistentIdentifier": True,
    "SupportedCommands": [
        "Play", "Playstate", "PlayNext", "PlayMediaSource",
        "SetVolume", "VolumeUp", "VolumeDown", "Mute", "Unmute", "ToggleMute",
        "SetAudioStreamIndex", "SetSubtitleStreamIndex", "ToggleFullscreen"],
}


class Listener(threading.Thread):
    """Keeps the websocket open and passes each message to `on_message`."""

    def __init__(self, server, on_message, on_logged_out):
        super().__init__(daemon=True, name="listener")
        self.server = server
        self.on_message = on_message
        self.on_logged_out = on_logged_out
        self.keepalive = 30
        self.retry = 1

    def run(self):
        while True:
            try:
                self.listen()
            except Exception as e:  # whatever it was, the answer is to reconnect
                log.warning("Disconnected (%s). Retrying in %ds.", e, self.retry)
                if self.logged_out():
                    self.on_logged_out()
                    return
            time.sleep(self.retry)
            self.retry = min(self.retry * 2, 30)

    def logged_out(self):
        try:
            self.server.request("GET", "/Users/Me")
        except ServerError as e:
            return e.status == 401
        return False

    def listen(self):
        # http -> ws, https -> wss
        ws = websocket.create_connection(
            "ws" + self.server.url("/socket")[4:],
            header={"Authorization": self.server.auth_header()},
            redirect_limit=0, timeout=15,
            sslopt={"cert_reqs": ssl.CERT_REQUIRED, "ca_certs": self.server.ca_file})
        try:
            self.server.request("POST", "/Sessions/Capabilities/Full", body=CAPABILITIES)
            log.info("Connected. Cast to '%s' from any Jellyfin app.",
                     self.server.device_name)
            self.retry = 1
            heard = next_ping = time.monotonic()
            while True:
                now = time.monotonic()
                if now - heard > self.keepalive * 3:
                    raise ConnectionError("the server went quiet")
                if now >= next_ping:
                    ws.send(json.dumps({"MessageType": "KeepAlive"}))
                    next_ping = now + self.keepalive
                ws.settimeout(max(0.1, next_ping - now))
                try:
                    text = ws.recv()
                except websocket.WebSocketTimeoutException:
                    continue
                if not text:
                    raise ConnectionError("the server closed the connection")
                heard = time.monotonic()
                self.handle(text)
        finally:
            ws.close()

    def handle(self, text):
        try:
            message = json.loads(text)
            kind, data = message["MessageType"], message.get("Data")
        except (ValueError, KeyError, TypeError):
            log.warning("Ignoring a malformed message")
            return
        if kind == "ForceKeepAlive" and isinstance(data, (int, float)):
            self.keepalive = max(1, data / 2)
        elif isinstance(data, dict):
            self.on_message(kind, data)
