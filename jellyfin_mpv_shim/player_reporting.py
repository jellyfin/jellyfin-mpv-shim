"""Telling the outside world what is playing.

Two audiences, one job. Jellyfin gets session/progress/stop reports over the
network; the browser's now-playing bar gets a compact snapshot through the
``on_playstate`` callback. Both are *outbound publication*, both run on
threads that are not the one driving playback, and both share the rule that a
report must never disturb what it is reporting on.

**Its own lock.** ``_tl_lock``, not ``_lock``. Server round trips happen under
it, and ``_lock`` is held for the whole of a playback start -- sharing one
would put a progress post behind a load and a load behind a progress post.
The reports themselves are handed to ``SessionReporter`` rather than sent
inline, because they used to sit on the advance path between episodes.

Never drain the reporter while holding ``_tl_lock``: ``_session_playing_safe``
takes it on the worker. The ABBA inversion between ``_lock`` and ``_tl_lock``
that this module is one half of is written up in
``docs/archive/SYNCPLAY_FINDINGS.md``.

**This module deliberately does not touch ``pause_ignore``** -- see the
comment in ``get_timeline_options``, which sits on the line that used to.

Before editing this file, read ``docs/mpv-backends.md``.
"""

import logging
import threading
import time
from typing import TYPE_CHECKING, Any, Callable, Optional

from .books import AUDIOBOOK_TYPE
from .i18n import _
from .media import segment_labels
from .serial_relay import SerialRelay
from .utils import item_is_audio, none_fallback, synchronous

log = logging.getLogger("player")


def _queue_len(video):
    """How many entries the playing queue holds, or 1 when it cannot be
    read. Never raises: this is on the publication path, where nothing may
    disturb what it is reporting on -- and 1 is the answer that changes
    nothing about the bar, so an unreadable queue keeps every control.
    """
    try:
        return len(video.parent.queue)
    except Exception:
        return 1


# noinspection PyUnresolvedReferences
def _server_uuid_of(video):
    """The uuid of the server a playing item came from, or None."""
    try:
        from .clients import clientManager

        return clientManager.uuid_for_client(getattr(video, "client", None))
    except Exception:
        log.debug("could not resolve the playing item's server",
                  exc_info=True)
    return None


def _mpris_on():
    """Whether MPRIS is running."""
    try:
        from . import mpris

        return mpris._service is not None
    except Exception:
        return False


def _inhibit_on():
    """Whether the Flatpak's screen inhibit is running."""
    try:
        from . import screen_inhibit

        return screen_inhibit.running()
    except Exception:
        return False


def _discord_on():
    """Whether Discord Rich Presence came up.

    The flag is player.py's -- it is set there only if the rich_presence
    import succeeded -- so inside a true branch the hooks are importable.
    Read per call rather than bound at import, for the same reason the
    backend globals are (see player_audio).
    """
    from .player import discord_presence

    return discord_presence


#: Guards `_playstate_owed`. A leaf: held for two assignments, never across
#: a read of mpv or a call out.
_PLAYSTATE_LOCK = threading.Lock()


class ReportingMixin:
    """Session reporting and now-playing publication for ``PlayerManager``."""

    #: Set by the UI (see PlayerManager.__init__); a class default so the
    #: mixin reports a stop without one.
    on_stopped_at: Optional[Callable[..., None]] = None
    #: A playstate read is owed: None, or whether a stop was signalled since
    #: the last read began. Class-level, like the relay, for players built
    #: with __new__.
    _playstate_owed: Optional[bool] = None
    _playstate_relay: Optional[SerialRelay] = None

    if TYPE_CHECKING:
        # Owned by PlayerManager, not by this mixin. Listed so the coupling
        # has a length: four pieces of state written, nine read, two methods
        # called. It was five until `pause_ignore` came off the list -- which
        # is the argument for keeping it.
        _player: Any
        _video: Any
        _reporter: Any
        _session_ready: Any
        _hud_skip: Any
        syncplay: Any
        start_time: Optional[float]
        repeat_mode: str
        on_playstate: Any
        last_seek: Any
        should_send_timeline: bool
        _last_playback_position: Any
        _last_offline_record: float

        def _finished_at_eof(self, video, playback_time) -> bool: ...

        def _handle_mpv_disconnect(self) -> None: ...

    def push_playstate(self, stopped=False):
        """Tell the now-playing bar, MPRIS and the screen inhibit that
        playback state changed.
        Never raises, never blocks and never takes MPV's lock.

        Only a signal: the snapshot is read on the relay's thread when it is
        delivered (`_deliver_playstate`), so every state delivered was read
        after every earlier one. Read here, on the caller's thread, a stop
        built before a new item could reach the browser after that item's
        own state and put the library back over it (F1). Signals waiting for
        a read coalesce into one; a stop among them still counts
        (`_read_playstate`)."""
        if (self.on_playstate is None and not _mpris_on()
                and not _inhibit_on()):
            return
        with _PLAYSTATE_LOCK:
            queued = self._playstate_owed is not None
            self._playstate_owed = bool(self._playstate_owed) or stopped
            relay = self._playstate_relay
            if relay is None:
                relay = self._playstate_relay = SerialRelay(
                    self._deliver_playstate, "playstate")
        if not queued:
            relay()

    def stop_playstates(self):
        """The app's exit: nothing is delivered after this. Bounded."""
        relay = self._playstate_relay
        if relay is not None:
            relay.stop()

    def _deliver_playstate(self):
        """The relay's half of push_playstate. During a re-open the bar's
        callback can wait on `_lock` for the build (docs/mpv-backends.md
        section 8). A ``stopped`` payload tells the bar to hide."""
        with _PLAYSTATE_LOCK:
            stopped, self._playstate_owed = bool(self._playstate_owed), None
        try:
            payload, video = self._read_playstate(stopped)
        except Exception:
            log.debug("could not read the playstate", exc_info=True)
            if _inhibit_on():
                # Toward released: on the stop edge the timeline pushes
                # "stopped" once, so a dropped read would strand it. A wrong
                # release lasts until the next 5 s tick.
                from . import screen_inhibit

                screen_inhibit.publish(None)
            return
        if payload is None:
            return
        if _inhibit_on():
            # Before the bar, which can wait on the player lock for a whole
            # start; publish() never blocks.
            from . import screen_inhibit

            screen_inhibit.publish(payload)
        bar = self.on_playstate
        if bar is not None:
            try:
                bar(payload)
            except Exception:
                log.exception("the playstate handler failed")
        if _mpris_on():
            from . import mpris

            mpris.publish(payload, video)

    def _read_playstate(self, stopped):
        """``(payload, video)``, or ``(None, video)`` while a start holds
        reports back. ``stopped`` is whether a stop was signalled."""
        from .player import _mpv_errors

        video = self._video
        if stopped and video is None:
            # Every explicit stop clears `_video` before it signals. This one
            # reports even mid-start: it is how a cancelled or failed start
            # ends. A stop whose read finds a live item reports that item.
            return {"stopped": True}, video
        if self._start_in_progress:
            # **Nothing is reported until the start has finished.** Two
            # ways a mid-start snapshot lies, both shipped:
            #
            # - Before `_video` is assigned the player looks stopped, and
            #   the browser read that as "playback ended" and dropped its
            #   loading screen over the start. The volume write before the
            #   file is handed over always pushes; so do the ticker and
            #   skippable-segment transitions.
            # - After it, the file is held paused until `_play_media`
            #   releases it (#785), so a snapshot says "paused". The
            #   now-playing bar appeared on it, and a SPACE pressed then
            #   was deferred behind the start's lock and toggled the
            #   released file back to paused.
            #
            # `_play_media` clears the flag and pushes once the file is
            # released; on SyncPlay, before play_done(), with the file still
            # held for the group, so that first report says "paused".
            return None, video
        try:
            aborted = self._player.playback_abort
        except _mpv_errors:
            aborted = True
        if video is None or aborted:
            return {"stopped": True}, video
        item = getattr(video, "item", None) or {}
        try:
            pos = self._player.playback_time
            duration = self._player.duration
            paused = self._player.pause
            volume = self._player.volume
            muted = self._player.mute
            fullscreen = getattr(self._player, "fullscreen", None)
        except _mpv_errors:
            return {"stopped": True}, video
        ranges = None
        try:
            cache = self._player.demuxer_cache_state
            if cache:
                ranges = [
                    [float(r["start"]), float(r["end"])]
                    for r in cache.get("seekable-ranges") or []
                ]
        except Exception:
            ranges = None
        # Chapters ride the snapshot rather than being read per frame.
        # The video HUD asks the player for them while it draws, which
        # is fine because it is only up during playback; the audio bar
        # is on screen for as long as the browser is, and on the jsonipc
        # backend every property read is an IPC round trip. They cannot
        # change within one item anyway, so pushing them with the rest
        # costs one extra read per state change and makes the bar free.
        #
        # This is what makes an audiobook navigable: a single .m4b is one
        # item whose chapters live in the file, so mpv is the only thing
        # that knows them -- the item's own Chapters array is the
        # server's scene index and is empty for one.
        chapters = []
        try:
            for chapter in (self._player.chapter_list or []):
                chapters.append({"title": chapter.get("title") or "",
                                 "time": float(chapter.get("time") or 0.0)})
        except Exception:
            chapters = []
        skip = self._hud_skip
        return {
            "stopped": False,
            # The rule, not a copy of it: the browser routes browse
            # vs HUD mode on this flag, so a second answer here would
            # hand the window away on the states it disagreed about.
            "is_audio": item_is_audio(item),
            # A book, not a song. The now-playing bar grows two things
            # for one -- skip-back-10 / skip-forward-30, and chapter
            # ticks on the scrubber -- because an audiobook is listened
            # to in hours across weeks, and "I missed that sentence" and
            # "skip the recap" are gestures nobody makes at a song.
            "is_audiobook": item.get("Type") == AUDIOBOOK_TYPE,
            # How many entries the queue holds. The bar hides its
            # previous/next buttons on a chaptered audiobook that is
            # alone in the queue: there a .m4b IS the whole book, so
            # those two buttons can only stop playback, sitting either
            # side of the chapter arrows that are the real answer.
            # Read off the queue rather than has_next/has_prev so one
            # number covers both, and so "is there anything else at
            # all" is answerable without knowing which end you are at.
            "queue_len": _queue_len(video),
            # Moves whenever the queue is written (Media.publish_queue);
            # the browser's queue view re-reads when it does.
            "queue_rev": getattr(getattr(video, "parent", None),
                                 "queue_rev", None),
            # A still image. The HUD hides its scrubber and time
            # readout for one: mpv reports a 5s "duration" from
            # --image-display-duration, which is real -- that is when
            # the next photo arrives -- but scrubbing within it means
            # nothing, and a progress bar crawling across a photo reads
            # as a video about to end.
            "is_photo": item.get("Type") == "Photo",
            "skip_label": (segment_labels(skip.type)[0]
                           if skip is not None else None),
            # Which queue entry this is, so the browser's queue view
            # can move its now-playing highlight without refetching.
            "id": getattr(video, "item_id", None),
            # Which server it came from. The headless cast screen fetches
            # the playing item to show it, and defaulting to the
            # browser's *selected* server would fetch the wrong thing —
            # or nothing — whenever they differ.
            "server_uuid": _server_uuid_of(video),
            "title": item.get("Name") or "",
            # Where an episode came from. The title alone is a lot less
            # useful than it looks ("Pilot", "Part One"), so the video
            # HUD shows these above it — the audio bar has its own
            # artist/album lines and ignores them. Raw fields, not a
            # formatted string: the view decides how to lay them out.
            #
            # Only for a real Episode: ParentIndexNumber/IndexNumber are
            # generic ordinals. A MusicVideo carries disc and track there
            # and is MediaType Video, so it reaches the HUD — and would
            # have been labelled "S1E3".
            "series_name": (item.get("SeriesName") or ""
                            if item.get("Type") == "Episode" else ""),
            "season": (item.get("ParentIndexNumber")
                       if item.get("Type") == "Episode" else None),
            "episode": (item.get("IndexNumber")
                        if item.get("Type") == "Episode" else None),
            "artist": ", ".join(item.get("Artists") or []),
            "album": item.get("Album") or "",
            "position": float(pos) if pos is not None else 0.0,
            "duration": (float(duration) if duration is not None
                         else float(video.get_duration() or 0.0)),
            "paused": bool(paused),
            "volume": int(volume) if volume is not None else 100,
            "muted": bool(muted),
            "favorite": bool((item.get("UserData") or {}).get("IsFavorite")),
            "repeat": self.repeat_mode,
            "fullscreen": bool(fullscreen),
            # buffered/seekable ranges in seconds, for the HUD's
            # seek-bar shading (None when the demuxer has none)
            "ranges": ranges,
            # [{"title", "time"}], empty when the file has none.
            "chapters": chapters,
        }, video

    def get_timeline_options(self, finished=False, video=None):
        from .player import _mpv_errors

        # PlaylistItemId is dynamically generated. A more stable Id will be used
        # if queue manipulation is added as a feature.
        # self._video can be nulled at any moment by another thread (stop,
        # mpv disconnect) — take one snapshot and use only the local from
        # here on. Callers must handle a None return.
        if video is None:
            video = self._video
        if video is None:
            return None
        if getattr(video, "is_photo", False) or video.playback_info is None:
            # A photo never went through PlaybackInfo -- it has no media
            # source, no play session and nothing to report progress
            # against. Reporting one anyway would also put every picture
            # you looked at into Continue Watching.
            #
            # The playback_info check is the belt: anything else that
            # reaches here without one is equally unreportable, and this
            # used to be an AttributeError three frames deep in stop().
            return None
        player = self._player

        # Cache player properties to reduce IPC calls (especially with external
        # MPV). Tolerate MPV being mid-shutdown — closing via the OSC 'x'
        # button can race the final timeline send and would otherwise crash.
        try:
            volume = player.volume
            mute = player.mute
            pause = player.pause
            duration = player.duration
            cache_buffering = player.cache_buffering_state
            playback_time = player.playback_time
        except _mpv_errors:
            volume = mute = pause = duration = cache_buffering = playback_time = None

        if playback_time is not None:
            self._last_playback_position = playback_time

        if finished and self._finished_at_eof(video, playback_time):
            # Genuine end-of-file: report the full duration so the item is
            # recorded as fully watched.
            #
            # `or` the last position rather than `or 0`: an item can reach a
            # real end-of-file with no duration we can name -- a stream file
            # inside a version set, which the server never probes (see
            # Video.get_duration). Reporting 0 for one of those says "put it
            # back to the beginning" at the exact moment the user finished
            # watching it, which is both a lost completion and a resume
            # position invented out of nothing. Where mpv stopped is the best
            # statement of the end we have.
            safe_pos = (video.get_duration() or playback_time
                        or self._last_playback_position or 0)
        elif finished:
            # "Finished" without a real EOF means an abort (decode/network
            # failure, or mpv already exited). Don't pretend it was watched to
            # the end — fall back to the last known position.
            if playback_time is None:
                safe_pos = self._last_playback_position
            else:
                safe_pos = playback_time
        else:
            safe_pos = playback_time or 0
        self.last_seek = safe_pos
        # NOT `self.pause_ignore = pause`. That flag means "the pause value we
        # just commanded" -- set_paused records it so mpv's echo of our own
        # change is recognised and not announced to SyncPlay as a local pause.
        # Writing mpv's live state here gave it a second, contradictory
        # meaning, and the sample was taken twenty-five lines and four mpv
        # property reads earlier, so it could be badly stale by now.
        # Overwriting a fresh guard with a stale sample makes the next genuine
        # local pause or unpause compare equal and get swallowed: the player
        # changes state and the group is never told. See
        # tests/test_syncplay_pause_ignore.py.
        options = {
            "VolumeLevel": int(none_fallback(volume, 100)),
            "IsMuted": mute,
            "IsPaused": pause,
            "RepeatMode": {"all": "RepeatAll", "one": "RepeatOne"}.get(
                self.repeat_mode, "RepeatNone"),
            # "MaxStreamingBitrate": 140000000,
            "PositionTicks": int(safe_pos * 10000000),
            "PlaybackStartTimeTicks": int(self.start_time * 10000000),
            "SubtitleStreamIndex": none_fallback(video.sid, -1),
            "AudioStreamIndex": none_fallback(video.aid, -1),
            "BufferedRanges": [],
            "PlayMethod": "Transcode" if video.is_transcode else "DirectPlay",
            "PlaySessionId": video.playback_info["PlaySessionId"],
            "PlaylistItemId": video.get_playlist_id(),
            "MediaSourceId": video.media_source["Id"],
            "CanSeek": True,
            "ItemId": video.item_id,
            "NowPlayingQueue": video.parent.queue,
        }
        if duration is not None:
            options["BufferedRanges"] = [
                {
                    "start": int(safe_pos * 10000000),
                    "end": int(
                        (
                            (
                                duration
                                - safe_pos * none_fallback(cache_buffering, 0) / 100
                            )
                            + safe_pos
                        )
                        * 10000000
                    ),
                }
            ]
        if _discord_on():
            try:
                from .rich_presence import send_presence
                if (
                    video.is_tv
                    and video.item.get("IndexNumber") is not None
                    and video.item.get("ParentIndexNumber") is not None
                ):
                    title = video.item.get("SeriesName")
                    subtitle = _("Season {0} - Episode {1}").format(
                        video.item.get("ParentIndexNumber"),
                        video.item.get("IndexNumber"),
                    )
                else:
                    title = video.item.get("Name")
                    subtitle = str(video.item.get("ProductionYear", ""))
                send_presence(
                    title,
                    subtitle,
                    playback_time,
                    duration,
                    not pause,
                    self.syncplay.current_group,
                    video.item.get("Type"),
                )
            except Exception:
                log.error("Could not send Discord Rich Presence.", exc_info=True)
        return options

    @synchronous("_tl_lock")
    def send_timeline(self):
        from .player import _mpv_errors

        video = self._video
        try:
            if (
                self.should_send_timeline
                and video
                and not self._player.playback_abort
            ):
                if video.client is not None:
                    # Hold progress until the (async) session_playing has opened
                    # the session, so a session_progress can't arrive first.
                    if not self._session_ready.is_set():
                        return
                    options = self.get_timeline_options(video=video)
                    if options is not None:
                        video.client.jellyfin.session_progress(options)
                    try:
                        if self.syncplay.is_enabled():
                            self.syncplay.sync_playback_time()
                    except:
                        log.error("Error syncing playback time.", exc_info=True)
                # ...and the local catalog gets it either way. **Not an
                # `elif`**, which is the bug this replaces: this site used
                # to be gated on being offline, and the catalog is what the
                # app reads when the server is away -- so it has to be
                # written while the server is still there. See
                # `_record_progress` for the second gate that had to come
                # off, and why there is now no gate here at all.
                #
                # Throttled, so this does not hammer SQLite on every 5s
                # tick.
                now = time.monotonic()
                if now - self._last_offline_record >= 30:
                    options = self.get_timeline_options(video=video)
                    if options is not None:
                        self._last_offline_record = now
                        self._record_progress(
                            video, options.get("PositionTicks"))
        except _mpv_errors:
            log.warning("MPV connection lost during timeline update.")
            self._handle_mpv_disconnect()

    @synchronous("_tl_lock")
    def _session_playing_safe(self, client, options):
        try:
            client.jellyfin.session_playing(options)
        except Exception:
            log.debug("session_playing failed", exc_info=True)
        finally:
            # Progress reports are gated on this — never leave it clear, even on
            # error, or timeline updates would stall for the whole session.
            self._session_ready.set()

    def _record_progress(self, video, position_ticks, finished=False):
        """Keep this position where the app can still read it offline.

        One helper for the three reporting paths, because the thing that
        went wrong here twice is a call site: first all three were gated on
        being *offline*, so the method that had just been made to write
        either way was never called when there was a server; then all three
        were gated on the video being an `OfflineVideo`, so streaming an
        episode you also had downloaded wrote nothing and the copy on disk
        never learned you had watched it.

        So the gate is gone rather than corrected. Both branches below are
        no-ops for an item this app holds no download of, and neither
        cares whether a server is reachable:

        * an `OfflineVideo` keeps `record_offline_progress`, which also owns
          the *replay queue* half -- the list of changes the server has not
          been told about, and still the one part that is offline-only;
        * anything else mirrors into the catalog by item id, which
          `db.update_userdata` answers False for when there is no row.

        Never raises: this runs on the timeline thread and on a daemon
        thread during teardown, and losing a resume position must not take
        a stop report down with it.
        """
        try:
            if hasattr(video, "record_offline_progress"):
                video.record_offline_progress(position_ticks, finished)
                return
            from .sync.manager import syncManager

            # The login that is playing, so the progress is filed under the
            # person watching rather than under whoever downloaded the copy.
            syncManager.mirror_playstate(
                getattr(video, "item_id", None), position_ticks,
                played=True if finished else None,
                server_uuid=_server_uuid_of(video))
        except Exception:
            log.warning("Could not record playback progress locally.",
                        exc_info=True)

    def send_timeline_initial(self):
        video = self._video
        if video is None or video.client is None:
            self._session_ready.set()
            return  # gone, or offline playback: no server session to open
        options = self.get_timeline_options(video=video)
        if options is None:
            self._session_ready.set()
            return
        # Open the session off the play path (a remote round-trip that would
        # otherwise delay switching tracks), but gate progress reports until it
        # completes so a session_progress can't race ahead of session_playing.
        #
        # On the shared reporter rather than its own thread: the stop for the
        # outgoing track is queued just before this, and the server blanks the
        # session on a stop, so a start that overtook it would be erased.
        self._session_ready.clear()
        self._reporter.submit(
            lambda: self._session_playing_safe(video.client, options),
            "session_playing")

    @synchronous("_tl_lock")
    def send_timeline_stopped(self, finished=False, options=None, client=None,
                              stopped=None):
        """``stopped`` is the video being reported when it may not be
        `_video` any more: one an explicit stop has already cleared, or one
        a report from another thread is about while a new start has replaced
        it. The once-per-video latch and the UI announcement both key on it;
        the progress record only when it is still the current video."""
        self.should_send_timeline = False

        video = self._video
        announced = video if stopped is None else stopped
        if announced is not None:
            # Under _tl_lock: a replace (play(), unlocked) can race the
            # advance for the same item.
            if getattr(announced, "stop_reported", False):
                return
            announced.stop_reported = True
        if options is None:
            options = self.get_timeline_options(finished, video=video)

        # Capture progress for the auto-advance / finish paths (stop()
        # handles the explicit-stop case before clearing self._video).
        #
        # No longer gated on being offline: this is the path that catches
        # "watched a while, backed out", which is most of how a resume
        # position is set at all -- the periodic tick above may never have
        # fired. Gating it was why a downloaded episode watched online and
        # then opened on a train started from the beginning.
        if (video is not None and options is not None
                and (stopped is None or stopped is video)):
            self._record_progress(video, options.get("PositionTicks"),
                                  finished)

        if client is None:
            client = video.client if video else None

        # If the video vanished under us (mpv shutdown/disconnect on another
        # thread), the stop report has been or will be sent by whoever tore it
        # down; a client of None means offline playback (no server session).
        # Either way, still run the local cleanup below.
        if announced is not None and options is not None:
            # Now (the page can say Resume at once), and again once the
            # report has reached the server -- behind it on the same FIFO --
            # because a re-read before that reads the pre-stop position.
            # Offline there is no server to wait for.
            self._announce_stop(announced, options.get("PositionTicks"),
                                finished, delivered=client is None)
        if options is not None and client is not None:
            # Queued, not called here: this runs on the advance path, and the
            # round trip used to sit between the last sample of one track and
            # the first of the next. Ordering against the following
            # session_playing is what the shared worker guarantees.
            ticks = options.get("PositionTicks")

            def stop_then_announce():
                # One job: "delivered" only once the server returned. The
                # worker swallows a failed report, so a separate job queued
                # behind it announced a stop the server never received, and
                # the page then believed a re-read holding the older
                # position. Undelivered, the page keeps its own.
                client.jellyfin.session_stop(options)
                if announced is not None:
                    self._announce_stop(announced, ticks, finished,
                                        delivered=True)

            self._reporter.submit(stop_then_announce, "session_stop")

        if _discord_on():
            try:
                from .rich_presence import clear_presence
                clear_presence()
            except Exception:
                log.error("Could not clear Discord Rich Presence.", exc_info=True)

    def _announce_stop(self, video, ticks, finished, delivered):
        """Tell the UI where this stop left the item. Never raises, and the
        callback must not block or call back in: this can run under the
        player's lock (docs/browser-shell.md on the thread contract)."""
        cb = self.on_stopped_at
        if cb is None:
            return
        try:
            from .clients import clientManager
            cb({"id": video.item_id, "ticks": ticks, "finished": finished,
                "delivered": delivered,
                "server": clientManager.uuid_for_client(video.client)})
        except Exception:
            log.debug("could not announce a stop to the UI", exc_info=True)

    def queue_played_mark(self, video, watched: bool = True):
        """Send an explicit watched/unwatched mark, BEHIND whatever is queued.

        The player's deliberate marks -- "Quit and Mark Unwatched", "Mark
        Watched and Skip", the force_set_played finish -- are each preceded by
        a stop report, and the stop must reach the server first: it carries a
        position, and a stop landing after the mark overwrites a fully-watched
        item with mid-episode progress, or restores a resume point on the item
        the user just marked unwatched.

        That used to be free, because both were synchronous and the call order
        was the delivery order. Once `session_stop` moved onto this FIFO and
        `set_played` stayed inline, the Python order stopped meaning anything:
        with a slow report already queued -- or an unreachable server -- the
        mark went first. Submitting it here puts it back in the same queue, so
        the ordering is the FIFO's rather than a coincidence of timing.
        """
        if video is None:
            return

        def mark():
            try:
                video.set_played(watched)
            except Exception:
                # Logged HERE, at warning, rather than left to the reporter's
                # `log.debug`. Both callers reach this through `put_task`, and
                # the action thread reported a failure at `log.exception` --
                # so moving the mark onto the queue, and nothing else, would
                # have taken a deliberate user action from loudly logged to
                # invisible. A watched mark that silently does not happen is
                # the shape that produces unreproducible reports.
                log.warning("Could not mark %s as %s.",
                            getattr(video, "item_id", "?"),
                            "played" if watched else "unplayed",
                            exc_info=True)

        self._reporter.submit(mark, "item_played")

    def release_stream(self, video):
        """Free ``video``'s server-side stream without blocking the caller.

        ``terminate_transcode`` is one or two blocking HTTP calls, and every
        teardown that reaches it is on a path the window is waiting on:
        ``stop()`` runs inline on the browser's loop thread whenever the
        player's lock happens to be free (run_action's fast path), and
        ``finished_callback`` holds the browser in the finished video until it
        returns. Against a server that is unreachable rather than refusing,
        those calls hang for the full socket timeout — which is exactly when
        the UI most obviously wedges, and it wedged *after* the picture was
        gone, so there was nothing on screen to explain it.

        The session reporter is the right worker rather than a fresh thread:
        one FIFO, so the release still lands in submission order with the stop
        report it accompanies, and ``terminate()`` drains it on the way out —
        so a live TV tuner is still freed by quitting the app.

        Callers that must know the stream is gone before asking for another
        one keep calling ``terminate_transcode`` directly; ``Video`` does that
        against its own source in ``get_playback_url``, which is what keeps
        re-resolving one item ordered. What is no longer ordered is stopping
        live TV and tuning a *different* channel: on a single-tuner box the
        close now has to win a race it used to be ahead of by construction.
        It is submitted before the browser has even repainted the library, so
        it has the whole of the user's navigation to land in.
        """
        if video is None or getattr(video, "stream_released", False):
            return
        video.stream_released = True
        # The ids as they are now: the job runs later, and Retry
        # renegotiates this same Video (`get_playback_url`).
        self._reporter.submit(video.stream_release(), "terminate_transcode")

    def upd_player_hide(self):
        video = self._video
        if video:
            self._player.keep_open = video.parent.has_next

    # Best-effort stop report for a video whose mpv is already gone; options
    # are built from bookkeeping, not player properties. Routed through
    # send_timeline_stopped so the webview and Discord presence cleanup run
    # like any other stop.
    def _report_stopped_offline(self, video):
        if getattr(video, "is_photo", False) or video.playback_info is None:
            # The second site of the same rule as get_timeline_options: a
            # photo never went through PlaybackInfo, so there is no play
            # session to free and no stop to report -- and reporting one
            # would put every picture looked at into Continue Watching.
            # Only this site is reached on a daemon thread with nothing
            # catching it, so the missing guard showed up as a bare
            # TypeError traceback whenever the window was closed on a photo.
            log.debug("no playback info to report a stop against")
            return
        options = {
            "PositionTicks": int((self.last_seek or 0) * 10000000),
            "PlaybackStartTimeTicks": int((self.start_time or 0) * 10000000),
            "PlayMethod": "Transcode" if video.is_transcode else "DirectPlay",
            "PlaySessionId": video.playback_info["PlaySessionId"],
            "ItemId": video.item_id,
        }
        # Keep the position locally so closing the mpv window doesn't lose
        # it -- online too, for the reason in send_timeline_stopped above.
        self._record_progress(video, options.get("PositionTicks"), False)
        try:
            self.send_timeline_stopped(options=options, client=video.client,
                                       stopped=video)
        except Exception:
            log.warning("Could not report playback stop to server.", exc_info=True)
        # Same worker as the stop report above, so the two still arrive in
        # this order — and this path runs while the window is being torn
        # down, which is not the moment to block on an unreachable server.
        self.release_stream(video)
