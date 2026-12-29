"""Connects the two halves: remote commands in, playback and reports out.

Everything here runs on one thread, fed by one queue, so there are no locks.
"""

import logging
import queue
import re
import time

import mpv

from .player import Player
from .server import Listener, ServerError

log = logging.getLogger("mini_shim")

TICKS = 10_000_000          # Jellyfin counts time in 10,000,000ths of a second
REPORT_EVERY = 5            # seconds between progress reports
NO_BITRATE_LIMIT = 1_000_000_000
NO_SUBTITLES = -1


def valid_ids(ids):
    return [i for i in ids or [] if isinstance(i, str)
            and re.fullmatch(r"[0-9a-fA-F]{32}|[0-9a-fA-F-]{36}", i)]


class Playing:
    """The one thing being played right now."""

    def __init__(self, item, info, source):
        self.item = item
        self.source = source
        self.session = info.get("PlaySessionId")
        self.streams = source.get("MediaStreams") or []
        self.transcode = bool(source.get("TranscodingUrl")) \
            and not source.get("SupportsDirectPlay")
        self.entry = None       # mpv's id for the file
        self.loaded = False
        self.start = 0          # seconds
        self.url = ""
        self.audio = None       # Jellyfin stream numbers
        self.subtitle = None
        self.audio_ids = {}     # Jellyfin stream number -> mpv track id
        self.subtitle_ids = {}

    @property
    def title(self):
        i = self.item
        if i.get("SeriesName"):
            number = "".join(f"{letter}{i[key]:02d}" for letter, key in
                             (("S", "ParentIndexNumber"), ("E", "IndexNumber"))
                             if isinstance(i.get(key), int))
            return " - ".join(filter(None, (i["SeriesName"], number, i.get("Name"))))
        return i.get("Name") or "Jellyfin"

    @property
    def duration(self):
        ticks = self.source.get("RunTimeTicks") or self.item.get("RunTimeTicks") or 0
        return ticks / TICKS


class App:
    def __init__(self, server, settings):
        self.server = server
        self.settings = settings
        self.events = queue.SimpleQueue()  # safe to use from a signal handler
        self.player = Player(self.post, settings, server.token, server.ca_file)
        self.ids = []           # the queue of Jellyfin item ids
        self.index = 0
        self.playing = None
        self.report_at = 0.0
        self.reported = 0.0

    def post(self, name, *args):
        self.events.put((name, args))

    # --- main loop ----------------------------------------------------------

    def run(self):
        """Returns when asked to exit; the value is the process's exit code."""
        Listener(self.server, lambda kind, data: self.post("remote", kind, data),
                 lambda: self.post("exit", 1)).start()
        try:
            while True:
                name, args = self.next_event()
                if name == "exit":
                    if args[0]:
                        log.error("The saved login is no longer valid. "
                                  "Run the 'login' command again.")
                    return args[0]
                self.handle(name, args)
        finally:
            self.handle("remote", ("Playstate", {"Command": "Stop"}))
            self.player.close()

    def next_event(self):
        while True:
            wait = None
            if self.playing and self.playing.loaded:
                wait = max(0, self.report_at - time.monotonic())
            try:
                return self.events.get(timeout=wait)
            except queue.Empty:
                self.report("/Progress")

    def handle(self, name, args):
        """Run one on_... method. Nothing a server or mpv does may stop the loop."""
        try:
            getattr(self, "on_" + name)(*args)
        except ServerError as e:
            log.error("%s", e)
            self.abandon_failed_start()
        except (mpv.ShutdownError, BrokenPipeError):
            log.debug("mpv closed while handling %s", name)
        except Exception:
            log.exception("Could not handle %s", name)
            self.abandon_failed_start()

    def abandon_failed_start(self):
        if self.playing is None:
            self.player.stop()

    # --- remote commands ----------------------------------------------------

    def on_remote(self, kind, data):
        """Only the commands listed here do anything."""
        if kind == "Play":
            self.remote_play(data)
        elif kind == "Playstate":
            self.remote_playstate(data)
        elif kind == "GeneralCommand":
            self.remote_general(data.get("Name"), data.get("Arguments") or {})

    def remote_play(self, data):
        ids = valid_ids(data.get("ItemIds"))
        if not ids:
            return
        command = data.get("PlayCommand")
        if self.playing and command == "PlayNext":
            self.ids[self.index + 1:self.index + 1] = ids
        elif self.playing and command == "PlayLast":
            self.ids += ids
        else:
            self.ids = ids
            self.index = min(max(0, data.get("StartIndex") or 0), len(ids) - 1)
            self.play(start=(data.get("StartPositionTicks") or 0) / TICKS,
                      audio=data.get("AudioStreamIndex"),
                      subtitle=data.get("SubtitleStreamIndex"),
                      source_id=data.get("MediaSourceId"))

    def remote_playstate(self, data):
        command = data.get("Command")
        if not self.playing:
            return
        p = self.player.mpv
        if command == "Stop":
            self.stop()
        elif command == "NextTrack":
            self.on_next()
        elif command == "PreviousTrack":
            self.on_previous()
        elif command == "PlayPause":
            p["pause"] = not p["pause"]
        elif command in ("Pause", "Unpause"):
            p["pause"] = command == "Pause"
        elif command == "Seek" and self.playing.loaded:
            p.seek(max(0, int(data["SeekPositionTicks"]) / TICKS), "absolute", "exact")

    def remote_general(self, command, arguments):
        if not self.playing:
            return
        p = self.player.mpv
        if command == "SetVolume":
            p["volume"] = min(100, max(0, int(arguments["Volume"])))
        elif command in ("VolumeUp", "VolumeDown"):
            step = 5 if command == "VolumeUp" else -5
            p["volume"] = min(100, max(0, p["volume"] + step))
        elif command in ("Mute", "Unmute"):
            p["mute"] = command == "Mute"
        elif command == "ToggleMute":
            p["mute"] = not p["mute"]
        elif command == "ToggleFullscreen":
            p["fullscreen"] = not p["fullscreen"]
        elif command == "SetAudioStreamIndex":
            self.select(audio=int(arguments["Index"]))
        elif command == "SetSubtitleStreamIndex":
            self.select(subtitle=int(arguments["Index"]))

    # --- events from mpv ----------------------------------------------------

    def on_loaded(self):
        if self.playing and not self.playing.loaded:
            self.playing.loaded = True
            self.set_up_tracks()
            self.report("")

    def on_changed(self):
        """Tell the server soon, but not for every step of a volume change."""
        self.report_at = min(self.report_at, self.reported + 0.5)

    def on_next(self):
        if self.index + 1 < len(self.ids):
            self.index += 1
            self.play()
        else:
            self.stop()

    def on_previous(self):
        self.index = max(0, self.index - 1)
        self.play()

    def on_closed(self):
        """The mpv window was closed. It reopens at the next cast."""
        self.finish()
        self.player.close()

    def on_ended(self, entry, reason):
        now = self.playing
        if not now or entry != now.entry:
            return  # about a file we already moved on from
        position = self.position()
        if reason == "failed" and not now.loaded:
            log.warning("mpv could not open it: %s",
                        self.server.explain_media_failure(now.url))
            if now.transcode:
                self.stop()
            else:
                log.info("Trying again with the server converting it.")
                self.play(now.start, now.audio, now.subtitle, now.source["Id"],
                          transcode=True)
        elif reason == "failed" or (now.duration and position < now.duration * 0.9 - 5):
            # A dropped connection looks like the end. Keep the resume point.
            log.warning("Playback broke off at %ds.", position)
            self.stop()
        else:
            self.finish(max(position, now.duration))
            if self.settings["autoplay_next"]:
                self.on_next()
            else:
                self.stop()

    # --- playback -----------------------------------------------------------

    def play(self, start=0, audio=None, subtitle=None, source_id=None, transcode=False):
        """Play self.ids[self.index]."""
        self.finish()
        transcode = transcode or self.settings["force_transcode"]
        bitrate = int(self.settings["max_bitrate_mbps"] * 1_000_000) or NO_BITRATE_LIMIT
        item = self.server.item(self.ids[self.index])
        item_id = item["Id"]
        # A stream number only counts together with a source. An item's own file
        # has the item's id.
        if source_id is None and (audio is not None or subtitle is not None):
            source_id = item_id
        info = self.server.playback_info(item_id, audio, subtitle, source_id,
                                         bitrate, transcode)
        sources = (info or {}).get("MediaSources") or []
        if not sources:
            raise ServerError(f"Nothing to play for '{item.get('Name')}'")
        source = next((s for s in sources if s.get("Id") == source_id), sources[0])

        now = Playing(item, info, source)
        now.start = start
        now.audio = source.get("DefaultAudioStreamIndex") if audio is None else audio
        now.subtitle = source.get("DefaultSubtitleStreamIndex") \
            if subtitle is None else subtitle
        if now.subtitle is None:
            now.subtitle = NO_SUBTITLES
        if now.transcode:
            now.url = self.server.media_url(source["TranscodingUrl"])
        elif source.get("SupportsDirectPlay") or source.get("SupportsDirectStream"):
            now.url = self.server.media_url(
                f"/Videos/{item_id}/stream?static=true&mediaSourceId={source['Id']}")
        else:
            raise ServerError(f"The server offers no way to play '{now.title}'")
        log.info("Playing %s (%s)", now.title,
                 "converted by the server" if now.transcode else "original file")
        now.entry = self.player.load(now.url, now.title, start, now.transcode)
        self.playing = now

    def finish(self, position=None):
        """Report the end of the current item, if any. mpv is left as it is."""
        now, at = self.playing, self.position() if position is None else position
        self.playing = None
        if not now:
            return
        try:
            self.server.report("/Stopped", {
                "ItemId": now.item["Id"], "MediaSourceId": now.source["Id"],
                "PlaySessionId": now.session, "PositionTicks": int(at * TICKS)})
            if now.transcode and now.session:
                self.server.stop_transcode(now.session)
        except ServerError as e:
            log.warning("Could not report the stop: %s", e)

    def stop(self):
        self.finish()
        self.player.stop()

    def position(self):
        """Seconds into the current item."""
        if self.playing and self.playing.loaded and self.player.position is not None:
            return self.player.position
        return self.playing.start if self.playing else 0

    # --- tracks -------------------------------------------------------------

    def set_up_tracks(self):
        """Work out which mpv track is which Jellyfin stream, then select."""
        now = self.playing
        subtitles = [s for s in now.streams if s.get("Type") == "Subtitle"]
        if not now.transcode:
            # The original file: its own tracks are in the same order in both.
            for kind, ids in (("Audio", now.audio_ids), ("Subtitle", now.subtitle_ids)):
                own = [s for s in now.streams
                       if s.get("Type") == kind and not s.get("IsExternal")]
                ids.update({s["Index"]: n for n, s in enumerate(own, 1)})
        for s in subtitles:
            wanted = s["Index"] == now.subtitle
            # Separate files are added. In a transcode, the server also hands
            # out the file's own subtitles this way, so only add the one in use.
            if s["Index"] in now.subtitle_ids or s.get("DeliveryMethod") != "External" \
                    or (now.transcode and not wanted):
                continue
            if s.get("IsExternalUrl"):
                log.warning("Skipping subtitles hosted on another site.")
                continue
            track = self.player.add_subtitle(
                self.server.media_url(s["DeliveryUrl"]),
                s.get("DisplayTitle") or "", s.get("Language") or "", wanted)
            if track is not None:
                now.subtitle_ids[s["Index"]] = track
        self.apply_tracks()

    def apply_tracks(self):
        now, p = self.playing, self.player.mpv
        if now.audio in now.audio_ids:
            p["aid"] = now.audio_ids[now.audio]
        p["sid"] = now.subtitle_ids.get(now.subtitle, "no")

    def select(self, audio=None, subtitle=None):
        """Switch track, asking the server for a new stream if it must."""
        now = self.playing
        if not now.loaded:
            return
        self.read_tracks()
        audio = now.audio if audio is None else audio
        subtitle = now.subtitle if subtitle is None else subtitle
        if not now.transcode and audio in (*now.audio_ids, now.audio) \
                and subtitle in (*now.subtitle_ids, NO_SUBTITLES):
            now.audio, now.subtitle = audio, subtitle
            self.apply_tracks()
        else:
            self.play(self.position(), audio, subtitle, now.source["Id"])

    def read_tracks(self):
        """Notice tracks switched with mpv's own keys."""
        now, p = self.playing, self.player.mpv
        if now.transcode:
            return
        for index, track in now.audio_ids.items():
            if p["aid"] == track:
                now.audio = index
        now.subtitle = next((index for index, track in now.subtitle_ids.items()
                             if p["sid"] == track), NO_SUBTITLES)

    # --- reports ------------------------------------------------------------

    def report(self, event):
        self.reported = time.monotonic()
        self.report_at = self.reported + REPORT_EVERY
        now, p = self.playing, self.player.mpv
        try:
            self.read_tracks()
            body = {
                "ItemId": now.item["Id"],
                "MediaSourceId": now.source["Id"],
                "PlaySessionId": now.session,
                "PlayMethod": "Transcode" if now.transcode else "DirectPlay",
                "PositionTicks": int(self.position() * TICKS),
                "IsPaused": bool(p["pause"]),
                "IsMuted": bool(p["mute"]),
                "VolumeLevel": int(p["volume"]),
                "AudioStreamIndex": now.audio,
                "SubtitleStreamIndex": now.subtitle,
                "CanSeek": True,
                "PlaylistItemId": f"item{self.index}",
                "NowPlayingQueue": [{"Id": i, "PlaylistItemId": f"item{n}"}
                                    for n, i in enumerate(self.ids)],
            }
            self.server.report(event, body)
        except ServerError as e:
            log.warning("Could not report progress: %s", e)
        except mpv.ShutdownError:
            pass  # the "closed" event is on its way
