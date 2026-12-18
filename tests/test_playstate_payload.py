"""The snapshot push_playstate hands the browser.

This is the seam between the player and the UI. The HUD tests inject a
playstate dict directly, so on their own they prove the *view* renders what
it is given and nothing about whether the player sends it — the exact shape
of "tested but never reaches the screen" this UI keeps producing. These
tests come at it from the other side.
"""

# Run as a script, this is what puts the repo root on sys.path -- without
# it `jellyfin_mpv_shim` resolves to whatever is pip-installed. A no-op
# under `discover`; tests/test_module_paths.py is the guard.
if __name__ == "__main__":
    import os
    import sys

    sys.path.insert(0, os.path.dirname(
        os.path.dirname(os.path.abspath(__file__))))

import sys
import threading
import time
import unittest
from unittest import mock

sys.argv = ["test"]      # the app parses argv on first config-dir resolution

from jellyfin_mpv_shim.conf import settings  # noqa: E402
from jellyfin_mpv_shim import mpv_events  # noqa: E402
from jellyfin_mpv_shim import player as player_module  # noqa: E402
from jellyfin_mpv_shim.player import PlayerManager  # noqa: E402


class _Player:
    """Just enough mpv for push_playstate to read through."""
    playback_abort = False
    playback_time = 12.0
    duration = 100.0
    pause = False
    volume = 80
    mute = False
    fullscreen = False
    demuxer_cache_state = None

    def __init__(self):
        #: Recorded, not swallowed. A stand-in that drops what it is handed
        #: makes the OSD-prompt branch unreachable while reporting a pass --
        #: which is what left "does the seek-to-skip prompt appear" checked
        #: by an `assertIn` against update()'s SOURCE.
        self.texts = []
        self.commands = []

    def command(self, name, *args):
        """`set` is how the shim writes a property it must not shadow.

        A string value, as mpv requires and as jsonipc does not coerce --
        see `_ShadowingPlayer.command`. Stored as the float it names, because
        every reader of `playback_time` here treats it as a number.
        """
        self.commands.append((name, *args))
        if name == "set":
            prop, value = args
            if not isinstance(value, str):
                raise ValueError("mpv's `set` wants a string, got %r"
                                 % (value,))
            setattr(self, prop.replace("-", "_"), float(value))

    def show_text(self, text, *a, **kw):
        """An automatic skip announces itself on the OSD."""
        self.texts.append(text)

    # The resume waits for `playback-time` (see _apply_resume_offset); it is
    # already set here, so that wait reads it and returns.
    def observe_property(self, name, handler):
        pass

    def unobserve_property(self, name, handler):
        pass


class _EmptyQueue:
    """update() drains its task queue first; there is nothing to drain."""

    @staticmethod
    def empty():
        return True


class _Video:
    item_id = "v1"

    def __init__(self, item):
        self.item = item

    def get_duration(self):
        return 100.0


def deliver(pm, stopped=False):
    """push_playstate, and wait for the relay to hand the state over: it is
    read and delivered on the relay's thread."""
    PlayerManager.push_playstate(pm, stopped=stopped)
    relay = pm._playstate_relay
    if relay is not None:
        assert relay.flush(5), "the playstate relay never delivered"
        relay.stop()


def snapshot(item):
    """Run the real push_playstate over a fake player and return the dict."""
    got = []
    pm = PlayerManager.__new__(PlayerManager)
    pm.on_playstate = got.append
    pm._video = _Video(item)
    pm._player = _Player()
    pm._hud_skip = None
    pm.repeat_mode = "none"
    pm._start_in_progress = False       # __init__ sets it; a start holds it
    deliver(pm)
    assert got, "push_playstate produced nothing"
    return got[0]


EPISODE = {
    "Name": "Pilot", "Type": "Episode", "MediaType": "Video",
    "SeriesName": "The Show", "ParentIndexNumber": 1, "IndexNumber": 2,
}
MOVIE = {"Name": "The Movie", "Type": "Movie", "MediaType": "Video"}
PHOTO = {"Name": "A Photo", "Type": "Photo", "MediaType": "Photo"}
SONG = {"Name": "A Song", "Type": "Audio", "MediaType": "Audio",
        "Artists": ["A Band"], "Album": "An Album"}
AUDIOBOOK = {"Name": "The Lantern Keeper", "Type": "AudioBook",
             "MediaType": "Audio", "Artists": ["Elena Farrow"],
             "Album": "The Lantern Keeper"}


class _RefusingPlayer:
    """An mpv that will not take the resume seek.

    A bare `SystemError` because that is what libmpv raises with nothing
    loaded (-12) -- it is in neither backend's error tuple, which is why
    `_apply_resume_offset` catches `Exception` rather than `_mpv_errors`.
    """

    #: Playback has started, so the resume's wait for it returns at once and
    #: these tests are about the seek itself.
    playback_time = 0.0

    def __init__(self):
        self.commands = []

    def observe_property(self, name, handler):
        pass

    def unobserve_property(self, name, handler):
        pass

    def command(self, *args):
        self.commands.append(args)
        raise SystemError("no file loaded")


class _AcceptingPlayer(_RefusingPlayer):
    def command(self, *args):
        self.commands.append(args)


class TestAFailedResumeStillReportsItsPosition(unittest.TestCase):
    """`last_seek` is set BEFORE the seek, and that is deliberate.

    A review asked for the assignment to move below the `command`, so that a
    resume which never happened is not recorded as a position reached. It must
    not: `last_seek` is `None` for the first item of a session, and the stop
    report reads `int((self.last_seek or 0) * 10000000)`
    (`player_reporting.py:643`) -- so a failed resume would report position
    ZERO and destroy the user's place, which is worse than reporting the
    position they asked to return to. `get_timeline_options` calls that case
    "a resume position invented out of nothing".

    [iw]: "the resume position ideally, and the resume seek shouldn't silently
    fail it should show an error message asking to retry otherwise it loses
    the user's watch progress". The error message is a separate feature (todo
    17); this pins the half that is settled.
    """

    RESUME = 2700.0

    def _apply(self, player):
        pm = PlayerManager.__new__(PlayerManager)
        pm._start_in_progress = False
        pm.last_seek = None
        pm._last_ui_seek_time = 0.0
        pm._load_failed = threading.Event()
        pm._player = player
        PlayerManager._apply_resume_offset(pm, self.RESUME)
        return pm

    def test_a_refused_seek_keeps_the_resume_position(self):
        pm = self._apply(_RefusingPlayer())

        self.assertEqual(self.RESUME, pm.last_seek)
        # The reporter's own expression, so the consequence is asserted and
        # not just the attribute: `or 0` is what turns None into position 0.
        self.assertEqual(self.RESUME, pm.last_seek or 0)

    def test_the_seek_was_actually_attempted(self):
        """The control: a method that returned early would pass the test
        above while resuming nothing."""
        pm = self._apply(_RefusingPlayer())

        self.assertEqual([("set", "playback-time", str(self.RESUME))],
                         pm._player.commands)

    def test_a_seek_that_lands_records_it_too(self):
        pm = self._apply(_AcceptingPlayer())

        self.assertEqual(self.RESUME, pm.last_seek)


class _StartingPlayer:
    """An mpv between "file opened" and "Starting playback...".

    `duration` is already known, which is what lets `_play_media` call the
    resume, but `playback-time` is unavailable and a `set` of it is refused
    until `start()` -- the window a local file opens in while mpv is still
    loading the subtitles beside it. Shaped like python-mpv-jsonipc: the
    observer is registered under mpv's dashed name and the property is read
    back as the underscored attribute.
    """

    def __init__(self):
        self.playback_time = None
        self.commands = []
        self._observers = {}

    def bind_property_observer(self, name, handler):
        oid = len(self._observers) + 1
        self._observers[oid] = (name, handler)
        return oid

    def unbind_property_observer(self, oid):
        self._observers.pop(oid, None)

    def start(self):
        self.playback_time = 0.0
        for name, handler in list(self._observers.values()):
            if name == "playback-time":
                handler(name, self.playback_time)

    def command(self, *args):
        self.commands.append(args)
        if args[:2] == ("set", "playback-time"):
            if self.playback_time is None:
                raise SystemError("property unavailable")
            self.playback_time = float(args[2])


class TestTheResumeWaitsForPlaybackToStart(unittest.TestCase):
    """mpv reports `duration` before it takes `playback-time`, and the seek
    used to go out in between: refused, swallowed, and the file played from
    the start (and the first timeline tick then reported that position)."""

    RESUME = 136.9

    def setUp(self):
        for target, name, value in (
                (player_module, "RESUME_READY_TIMEOUT", 2),
                (mpv_events, "POLL_INTERVAL_SECS", 0.01)):
            patcher = mock.patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def _apply(self, player, start_after=None, load_failed=False):
        pm = PlayerManager.__new__(PlayerManager)
        pm.last_seek = None
        pm._last_ui_seek_time = 0.0
        pm._load_failed = threading.Event()
        if load_failed:
            pm._load_failed.set()
        pm._player = player
        if start_after is not None:
            threading.Timer(start_after, player.start).start()
        t0 = time.monotonic()
        PlayerManager._apply_resume_offset(pm, self.RESUME)
        return pm, time.monotonic() - t0

    def test_the_seek_waits_for_playback_and_lands(self):
        player = _StartingPlayer()
        pm, _ = self._apply(player, start_after=0.2)

        self.assertEqual(self.RESUME, player.playback_time)
        self.assertEqual([("set", "playback-time", str(self.RESUME))],
                         player.commands)
        self.assertEqual(self.RESUME, pm.last_seek)

    def test_the_poll_finds_it_when_the_event_is_lost(self):
        """The external backend has been seen to drop property-change
        events; the wait's poll reads the attribute instead."""
        player = _StartingPlayer()
        player.start = lambda: setattr(player, "playback_time", 0.0)
        _, took = self._apply(player, start_after=0.2)

        self.assertEqual(self.RESUME, player.playback_time)
        # Found by the poll, not by running out the wait and seeking anyway.
        self.assertLess(took, 1)

    def test_a_failed_load_does_not_wait(self):
        player = _StartingPlayer()
        pm, took = self._apply(player, load_failed=True)

        self.assertLess(took, 1)
        # Still tried, as before the wait existed; still the resume position.
        self.assertEqual([("set", "playback-time", str(self.RESUME))],
                         player.commands)
        self.assertEqual(self.RESUME, pm.last_seek)

    def test_a_timeout_still_tries_the_seek(self):
        player = _StartingPlayer()
        pm, took = self._apply(player)

        self.assertGreaterEqual(took, 2)
        self.assertEqual([("set", "playback-time", str(self.RESUME))],
                         player.commands)
        self.assertEqual(self.RESUME, pm.last_seek)


class TestAStartInFlightIsNotAStop(unittest.TestCase):
    """`_video` is assigned only once the open succeeds, so for the whole of a
    load the player looks stopped from in here. Every incidental push during
    one therefore reported "stopped" -- and the browser reads that as
    "playback ended", drops its loading screen and returns to the library over
    the start the user is waiting for.

    There is always at least one such push: `_play_media` writes the persisted
    per-type volume before mpv is handed the file, and the volume observer
    pushes on the change.
    """

    def _push(self, video=None, starting=False, stopped=False):
        got = []
        pm = PlayerManager.__new__(PlayerManager)
        pm.on_playstate = got.append
        pm._video = video
        pm._player = _Player()
        pm._hud_skip = None
        pm.repeat_mode = "none"
        pm._start_in_progress = starting
        deliver(pm, stopped=stopped)
        return got

    def test_an_incidental_push_mid_start_reports_nothing(self):
        self.assertEqual(self._push(starting=True), [],
                         "a load reported itself stopped")

    def test_an_explicit_stop_mid_start_still_reports(self):
        """Which is how a cancelled or failed start ends -- the stop path
        passes stopped=True, and the browser needs it to leave the screen."""
        self.assertEqual(self._push(starting=True, stopped=True),
                         [{"stopped": True}])

    def test_a_real_stop_still_reports(self):
        """No start in flight and no video: playback genuinely ended."""
        self.assertEqual(self._push(), [{"stopped": True}])

    def test_nothing_is_reported_until_the_start_has_finished(self):
        """Once the video lands the file is still held paused (#785), so a
        snapshot then says "paused" about a film about to play."""
        self.assertEqual(self._push(video=_Video(MOVIE), starting=True), [])

    def test_once_the_start_has_finished_the_snapshot_is_real(self):
        got = self._push(video=_Video(MOVIE), starting=False)
        self.assertTrue(got and got[0].get("stopped") is False,
                        "the snapshot went missing once the start ended: %r"
                        % (got,))


class TestEpisodeContext(unittest.TestCase):
    def test_an_episode_carries_its_series_and_numbering(self):
        st = snapshot(EPISODE)
        self.assertEqual(st["title"], "Pilot")
        self.assertEqual(st["series_name"], "The Show")
        self.assertEqual(st["season"], 1)
        self.assertEqual(st["episode"], 2)

    def test_a_movie_carries_no_context(self):
        st = snapshot(MOVIE)
        self.assertEqual(st["series_name"], "")
        self.assertIsNone(st["season"])
        self.assertIsNone(st["episode"])

    def test_missing_numbering_is_none_not_zero(self):
        """Zero is a real season — Specials. None means the server didn't
        say, and the HUD must not render "S0E0" for it."""
        item = dict(EPISODE)
        del item["ParentIndexNumber"]
        del item["IndexNumber"]
        st = snapshot(item)
        self.assertIsNone(st["season"])
        self.assertIsNone(st["episode"])
        self.assertEqual(st["series_name"], "The Show")

    def test_season_zero_survives_as_zero(self):
        item = dict(EPISODE, ParentIndexNumber=0)
        self.assertEqual(snapshot(item)["season"], 0)


class TestOnlyEpisodesGetEpisodeContext(unittest.TestCase):
    """ParentIndexNumber/IndexNumber are generic ordinals. A MusicVideo puts
    disc and track there and is MediaType Video, so it reaches the HUD —
    and would have been captioned "S1E3"."""

    def test_a_music_video_is_not_labelled_like_an_episode(self):
        from jellyfin_mpv_shim.mpvtk_browser.hud import _episode_context
        st = snapshot({"Name": "The Video", "Type": "MusicVideo",
                       "MediaType": "Video", "ParentIndexNumber": 1,
                       "IndexNumber": 3, "Album": "An Album"})
        self.assertIsNone(st["season"])
        self.assertIsNone(st["episode"])
        self.assertEqual(_episode_context(st), "")

    def test_a_plain_video_with_ordinals_is_not_labelled_either(self):
        from jellyfin_mpv_shim.mpvtk_browser.hud import _episode_context
        st = snapshot({"Name": "Clip", "Type": "Video", "MediaType": "Video",
                       "ParentIndexNumber": 2, "IndexNumber": 7})
        self.assertEqual(_episode_context(st), "")

    def test_a_real_episode_still_is(self):
        from jellyfin_mpv_shim.mpvtk_browser.hud import _episode_context
        self.assertEqual(_episode_context(snapshot(EPISODE)),
                         "The Show   ·   S1E2")


class TestTheAudioBarIsUnaffected(unittest.TestCase):
    """The now-playing bar shares this payload and shows artist/album under
    the title, so the new keys must not disturb what it reads."""

    def test_a_song_still_reports_title_artist_and_album(self):
        st = snapshot(SONG)
        self.assertEqual(st["title"], "A Song")
        self.assertEqual(st["artist"], "A Band")
        self.assertEqual(st["album"], "An Album")
        self.assertTrue(st["is_audio"])

    def test_a_song_has_empty_context_rather_than_missing_keys(self):
        st = snapshot(SONG)
        self.assertEqual(st["series_name"], "")


class TestAudiobooksAreToldFromSongs(unittest.TestCase):
    """The audio bar grows skip-back-10 / skip-forward-30 and chapter ticks
    for a book and not for a song, so the snapshot has to say which it is.

    An AudioBook IS an Audio item -- same MediaType, same pipeline -- so
    `is_audio` cannot answer this and a second field has to.
    """

    def test_an_audiobook_says_so(self):
        st = snapshot(AUDIOBOOK)
        self.assertTrue(st["is_audio"])
        self.assertTrue(st["is_audiobook"])

    def test_a_song_does_not(self):
        st = snapshot(SONG)
        self.assertTrue(st["is_audio"])
        self.assertFalse(st["is_audiobook"])

    def test_a_video_does_not(self):
        self.assertFalse(snapshot(MOVIE)["is_audiobook"])


class TestChaptersRideTheSnapshot(unittest.TestCase):
    """Read once per push rather than per frame.

    The video HUD asks the player for its chapters while it draws, which is
    fine because it is only up during playback. The audio bar is on screen
    for as long as the browser is, and on the jsonipc backend every property
    read is an IPC round trip -- so a per-frame read there is a round trip
    per frame, for a list that cannot change within one item.
    """

    class _WithChapters(_Player):
        chapter_list = [{"title": "One", "time": 0},
                        {"title": "Two", "time": 300.5}]

    def _snapshot(self, player):
        got = []
        pm = PlayerManager.__new__(PlayerManager)
        pm._start_in_progress = False
        pm.on_playstate = got.append
        pm._video = _Video(AUDIOBOOK)
        pm._player = player
        pm._hud_skip = None
        pm.repeat_mode = "none"
        deliver(pm)
        return got[0]

    def test_chapters_are_carried(self):
        st = self._snapshot(self._WithChapters())
        self.assertEqual(st["chapters"],
                         [{"title": "One", "time": 0.0},
                          {"title": "Two", "time": 300.5}])

    def test_a_file_with_none_carries_an_empty_list(self):
        # Not a missing key: the bar reads it unconditionally, and a fake
        # that omitted it would make every chapter control unreachable
        # while the tests still passed.
        st = self._snapshot(_Player())
        self.assertEqual(st["chapters"], [])


class TestTheHudRendersWhatThePlayerSends(unittest.TestCase):
    """Join the two halves: feed a real snapshot to the HUD's formatter."""

    def test_the_context_line_comes_out_of_a_real_snapshot(self):
        from jellyfin_mpv_shim.mpvtk_browser.hud import _episode_context
        self.assertEqual(_episode_context(snapshot(EPISODE)),
                         "The Show   ·   S1E2")

    def test_a_movie_snapshot_yields_no_context_line(self):
        from jellyfin_mpv_shim.mpvtk_browser.hud import _episode_context
        self.assertEqual(_episode_context(snapshot(MOVIE)), "")


if __name__ == "__main__":
    unittest.main()


class TestTheServerTheItemCameFrom(unittest.TestCase):
    """The headless cast screen fetches the playing item to show it, and
    the browser's *selected* server is not necessarily where that item
    lives. Guessing it fetches the wrong thing, or nothing, on a
    multi-server setup — so the payload carries the real one.

    Asserted on the PRODUCER. The consumer tests feed a payload in by hand,
    so deleting this key upstream leaves them all green while the cast
    screen quietly stops updating."""

    def _snapshot_with_client(self, client, clients):
        import jellyfin_mpv_shim.clients as clients_mod

        real = clients_mod.clientManager
        # A real ClientManager with just the registry filled in, not a
        # stand-in carrying `clients` alone: the lookup goes through
        # `uuid_for_client`, and an object that models the attribute but
        # not the method answers None for every server.
        import threading

        fake = clients_mod.ClientManager.__new__(clients_mod.ClientManager)
        fake._client_lock = threading.RLock()
        fake.clients = clients
        clients_mod.clientManager = fake
        self.addCleanup(lambda: setattr(clients_mod, "clientManager", real))

        got = []
        pm = PlayerManager.__new__(PlayerManager)
        pm._start_in_progress = False
        pm.on_playstate = got.append
        video = _Video(MOVIE)
        video.client = client
        pm._video = video
        pm._player = _Player()
        pm._hud_skip = None
        pm.repeat_mode = "none"
        deliver(pm)
        return got[0]

    def test_it_reports_the_uuid_of_the_playing_item_s_server(self):
        client = object()
        state = self._snapshot_with_client(
            client, {"srv-a": object(), "srv-b": client})
        self.assertEqual(state["server_uuid"], "srv-b")

    def test_an_unknown_client_is_none_rather_than_a_wrong_guess(self):
        state = self._snapshot_with_client(object(), {"srv-a": object()})
        self.assertIsNone(state["server_uuid"])

    def test_the_key_is_always_present(self):
        """The consumer reads it with .get(), but a key that comes and goes
        is how "it works on my machine" starts."""
        state = self._snapshot_with_client(object(), {})
        self.assertIn("server_uuid", state)


class TestPhotoFlag(unittest.TestCase):
    """The HUD hides its scrubber for a still.

    mpv reports a duration for a photo -- --image-display-duration, i.e.
    when the next one arrives -- which is real but not seekable, and a
    progress bar crawling across a picture reads as a video about to end.
    """

    def test_a_photo_is_flagged(self):
        self.assertTrue(snapshot(PHOTO)["is_photo"])

    def test_a_video_is_not(self):
        self.assertFalse(snapshot(MOVIE)["is_photo"])

    def test_the_key_is_always_present(self):
        self.assertIn("is_photo", snapshot(SONG))


class TestSkipButtonIsIndependentOfSeekToSkip(unittest.TestCase):
    """The Skip Intro *button* and seek-to-skip are two different features
    that happen to call the same verb.

    ``skip_intro_on_seek`` is off by default: hijacking a seek the user
    asked for is opt-in. The button is not -- it is gated on
    ``skip_intro_enable`` (default on) and surfaces through this payload's
    ``skip_label``. Turning the seek behaviour off must not take the button
    with it, which is the regression this pins; nothing else asserts the
    two are separate.
    """

    def _label(self, seg_type):
        got = []
        pm = PlayerManager.__new__(PlayerManager)
        pm._start_in_progress = False
        pm.on_playstate = got.append
        pm._video = _Video(EPISODE)
        pm._player = _Player()
        pm._hud_skip = type("Seg", (), {"type": seg_type})()
        pm.repeat_mode = "none"
        deliver(pm)
        return got[0]["skip_label"]

    def test_the_two_labels_are_distinct(self):
        """The payload half: ``_hud_skip`` carries the live segment and its
        type picks the wording. Whether that segment gets SET is decided in
        ``update()`` — see TestTheButtonSurvivesSeekToSkipBeingOff, which is
        where the coupling this class used to claim actually lives.
        """
        self.assertEqual(self._label("Intro"), "Skip Intro")
        self.assertEqual(self._label("Outro"), "Skip Credits")

    def test_no_live_segment_means_no_button(self):
        self.assertIsNone(snapshot(EPISODE)["skip_label"])


class TestTheButtonSurvivesSeekToSkipBeingOff(unittest.TestCase):
    """Seek-to-skip is opt-in; the Skip button is not, and turning the first
    off must not take the second with it.

    Driven through the real ``update()``, because that is where ``_hud_skip``
    is decided. The previous version of this patched ``skip_intro_on_seek``
    around ``push_playstate``, which never reads it — the setting appears
    nowhere in ``player_reporting.py`` — so it asserted the labels and
    guaranteed nothing about the coupling its docstring named. Injecting the
    regression (making the button honour the seek setting) left the whole
    suite green.
    """

    class _Intro:
        type = "Intro"
        has_triggered = False

    def _pm(self, in_group=False, ready=False):
        pm = PlayerManager.__new__(PlayerManager)
        pm._start_in_progress = False
        pm.evt_queue = _EmptyQueue()
        pm._pump_trickplay = lambda: None
        pm.push_playstate = lambda: None
        pm._hud_skip = None
        pm.is_in_intro = False
        pm._last_intro_msg_time = 0
        pm.mpvtk_active = True
        pm._osc_style_resolved = "mpvtk"
        pm.skips = []
        pm.skip_intro = lambda: pm.skips.append(1)
        pm.syncplay = type("S", (), {"is_enabled": staticmethod(
            lambda: in_group)})()
        pm._player = _Player()
        pm._video = _Video(EPISODE)
        pm._video.get_current_intro = lambda _t: (ready, self._Intro())
        # The tail of update() polls for a lost EOF; give it the state that
        # makes it a no-op, so this test is about the branch above it and
        # update() still runs to the end unguarded.
        pm.last_update = type("T", (), {"restart": staticmethod(
            lambda: None)})()
        pm.is_paused = lambda: False
        pm.should_send_timeline = False
        return pm

    def _hud_skip_after_update(self, in_group=False, ready=False,
                               osc_style=None, mpvtk_active=None, **flags):
        pm = self._pm(in_group=in_group, ready=ready)
        if osc_style is not None:
            pm._osc_style_resolved = osc_style
        if mpvtk_active is not None:
            pm.mpvtk_active = mpvtk_active
        self._last_pm = pm
        patches = [mock.patch.object(settings, k, v)
                   for k, v in flags.items()]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        PlayerManager.update(pm)
        return pm._hud_skip

    def _prompts(self):
        return [t for t in self._last_pm._player.texts if "Skip" in t]

    def test_the_skip_prompt_falls_back_to_the_osd_without_a_hud(self):
        """The HUD's Skip button is the mpvtk surface for "ask" mode; with
        no HUD the OSD "Seek to Skip" prompt is the one left.

        Was an `assertIn('== "mpvtk"')` against `update()`'s SOURCE, which
        passes for any arrangement of that string -- including the one this
        pair of tests exists to tell apart."""
        from jellyfin_mpv_shim.conf import settings

        with mock.patch.object(settings, "skip_intro_on_seek", True):
            self.assertIsNone(
                self._hud_skip_after_update(osc_style="none",
                                            segment_intro="ask"))
        self.assertTrue(self._prompts(),
                        "no HUD and no OSD prompt either: the segment is "
                        "unskippable")

    def test_the_osd_prompt_is_silent_when_seeking_would_not_skip(self):
        """The message is "Seek to Skip X" and `skip_intro_on_seek` is OFF by
        default, so on a classic OSC it told the user to make a gesture that
        does nothing -- for the whole of every intro, every episode.

        Reported: "Seek to skip doesn't seem to actually work via keyboard,
        but I have 'Skip intro on seek' turned off so the prompt shouldn't
        appear."
        """
        from jellyfin_mpv_shim.conf import settings

        with mock.patch.object(settings, "skip_intro_on_seek", False):
            self._hud_skip_after_update(osc_style="none", segment_intro="ask")
        self.assertEqual([], self._prompts(),
                         "the prompt named a gesture that is switched off")

    def test_the_osd_prompt_returns_when_the_gesture_works(self):
        """The control -- and the half a blanket suppression would break."""
        from jellyfin_mpv_shim.conf import settings

        with mock.patch.object(settings, "skip_intro_on_seek", True):
            self._hud_skip_after_update(osc_style="none", segment_intro="ask")
        self.assertTrue(self._prompts(),
                        "seeking skips, but nothing said so")

    def test_the_hud_suppresses_the_osd_prompt(self):
        self.assertIsNotNone(
            self._hud_skip_after_update(osc_style="mpvtk",
                                        segment_intro="ask"))
        self.assertEqual([], self._prompts(),
                         "both surfaces offered the same skip")

    def test_casting_gets_neither_a_detached_renderer_nor_the_osd(self):
        """Reported: "seek to skip" shows when casting.

        `mpvtk_active` is false while the renderer is detached -- which is
        what casting is -- and it was ANDed into the same flag that decides
        whether the OSD text is the fallback. Those are two questions: there
        IS a HUD, it is simply not attached this moment, and a cast target
        has no local keyboard to seek with. The segment is still tracked, so
        the playstate carries `skip_label` for whatever is driving.
        """
        self.assertIsNotNone(
            self._hud_skip_after_update(osc_style="mpvtk",
                                        mpvtk_active=False,
                                        segment_intro="ask"),
            "the segment was not tracked, so nothing can offer the skip")
        self.assertEqual([], self._prompts(),
                         "the OSD prompt appeared on a cast target")

    def test_a_group_is_offered_the_button_instead_of_being_skipped(self):
        """SyncPlay used to turn segment handling off entirely -- no auto
        skip, and no button either, so watching a series together meant
        sitting through every intro with the feature apparently broken.

        Automatic is the part that cannot survive a group: a skip is a seek
        and a seek is everyone's, so an automatic one yanks the room and
        several members set to `always` race to do it. The button is offered
        instead, which makes the seek one deliberate act.
        """
        self.assertIsNotNone(
            self._hud_skip_after_update(in_group=True, ready=True,
                                        segment_intro="always"),
            "a group got no Skip button at all")
        self.assertEqual(
            self._last_pm.skips, [],
            "the intro was skipped automatically, which seeks the whole group")

    def test_asking_still_asks_in_a_group(self):
        self.assertIsNotNone(
            self._hud_skip_after_update(in_group=True, segment_intro="ask"))
        self.assertEqual(self._last_pm.skips, [])

    def test_alone_always_still_skips_by_itself(self):
        """The control: nothing about the solo behaviour moved."""
        self.assertIsNone(
            self._hud_skip_after_update(in_group=False, ready=True,
                                        segment_intro="always"),
            "a solo viewer was shown a button instead of being skipped")
        self.assertEqual(self._last_pm.skips, [1])

    def test_off_stays_off_in_a_group(self):
        self.assertIsNone(
            self._hud_skip_after_update(in_group=True, segment_intro="off"))
        self.assertEqual(self._last_pm.skips, [])

    def test_the_button_is_offered_with_seek_to_skip_turned_off(self):
        self.assertIsNotNone(
            self._hud_skip_after_update(skip_intro_on_seek=False,
                                        segment_intro="ask"),
            "turning seek-to-skip off took the button with it")

    def test_turning_the_button_itself_off_does_remove_it(self):
        """The other direction, or the test above passes on a button that
        can never be turned off at all."""
        self.assertIsNone(
            self._hud_skip_after_update(skip_intro_on_seek=True,
                                        segment_intro="off",
                                        segment_outro="off"))

    def test_always_skips_instead_of_offering(self):
        """The third state the booleans could only express as a pair."""
        self.assertIsNone(
            self._hud_skip_after_update(segment_intro="always"))


class TestReportingIsWiredIn(unittest.TestCase):
    """``push_playstate`` and the timeline reports live in ``ReportingMixin``.

    Everything above drives them through ``PlayerManager``, which is what
    makes it worth stating outright that the inheritance is what puts them
    there — a mixin that stopped being inherited would take session reporting
    and the now-playing bar with it, silently.
    """

    def test_the_player_inherits_it_and_the_methods_resolve_to_it(self):
        from jellyfin_mpv_shim.player_reporting import ReportingMixin

        self.assertTrue(issubclass(PlayerManager, ReportingMixin))
        for name in ("push_playstate", "get_timeline_options", "send_timeline",
                     "send_timeline_initial", "send_timeline_stopped",
                     "_report_stopped_offline", "upd_player_hide"):
            self.assertIs(getattr(PlayerManager, name),
                          getattr(ReportingMixin, name),
                          "%s is no longer the mixin's" % name)

    def test_the_timeline_methods_still_take_the_timeline_lock(self):
        """``_tl_lock``, not ``_lock``: server round trips happen under it and
        ``_lock`` is held for the whole of a playback start."""
        import inspect

        from jellyfin_mpv_shim.player_reporting import ReportingMixin

        for name in ("send_timeline", "send_timeline_stopped",
                     "_session_playing_safe"):
            src = inspect.getsource(getattr(ReportingMixin, name))
            self.assertIn('synchronous("_tl_lock")', src,
                          "%s lost its timeline lock" % name)

    def test_importing_it_pulls_in_neither_player_nor_a_backend(self):
        # Same guard as player_audio: the backend globals and the Discord
        # flag are read per call, and hoisting them to module scope breaks
        # the integration harness's fake-mpv swap.
        import subprocess

        code = ("import sys; sys.argv=[sys.argv[0]];"
                "import jellyfin_mpv_shim.player_reporting;"
                "bad=[m for m in ('jellyfin_mpv_shim.player','mpv',"
                "'python_mpv_jsonipc') if m in sys.modules];"
                "print(','.join(bad))")
        out = subprocess.run([sys.executable, "-c", code],
                             capture_output=True, text=True, timeout=120)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(out.stdout.strip(), "",
                         "player_reporting captured the backend at import time")


class TestVolumeAndMuteReachTheUI(unittest.TestCase):
    """#618: the HUD's mute button took up to a second and a half to change.

    Its icon reads the playstate snapshot, and nothing pushed one when the
    volume or the mute flag moved -- the only thing that did was the
    browser's 1s ticker. Pause never had the problem because ``pause`` has
    been observed all along, which is why the two felt so different.
    """

    def test_both_properties_are_observed(self):
        import inspect

        src = inspect.getsource(PlayerManager._bind_mpv_handlers)
        for prop in ("mute", "volume"):
            self.assertIn('self._observe("%s"' % prop, src,
                          "%s is not observed, so the UI only learns about "
                          "it on the next tick" % prop)

    def test_the_handler_pushes_a_snapshot(self):
        got = []
        pm = PlayerManager.__new__(PlayerManager)
        pm._start_in_progress = False
        pm.on_playstate = got.append
        pm._video = _Video({"Name": "x"})
        pm._player = _Player()
        pm._hud_skip = None
        pm.repeat_mode = "none"
        PlayerManager._on_volume_change(pm, "mute", True)
        relay = pm._playstate_relay
        self.assertIsNotNone(relay, "the observer pushed no playstate")
        self.addCleanup(relay.stop)
        relay.flush(5)
        self.assertTrue(got, "the observer pushed no playstate")
        self.assertIn("muted", got[0])

    def test_it_does_not_go_through_the_timeline_thread(self):
        """timeline_handle() would also POST progress to the server, which
        is not what a volume nudge is worth. Read the code, not the
        docstring -- which says the same thing and would satisfy a naive
        substring check on its own."""
        import inspect

        src = inspect.getsource(PlayerManager._on_volume_change)
        body = src.split('"""')[2]
        self.assertNotIn("timeline_handle", body)
        self.assertIn("push_playstate", body)


class TestChapterJump(unittest.TestCase):
    """Where a previous/next-chapter jump lands. One rule, two callers: the
    HUD's chapter buttons and the mouse's back/forward buttons (#614)."""

    CHAPTERS = [{"time": 0.0}, {"time": 40.0}, {"time": 80.0}]

    def target(self, pos, direction):
        from jellyfin_mpv_shim.player import chapter_target
        return chapter_target(self.CHAPTERS, pos, direction)

    def test_back_restarts_the_chapter_you_are_in(self):
        self.assertEqual(self.target(50.0, -1), 40.0)

    def test_back_within_the_grace_goes_to_the_one_before(self):
        """Every player does this, and it is what makes a double-press
        mean "no, the previous one"."""
        self.assertEqual(self.target(41.0, -1), 0.0)

    def test_back_from_the_first_chapter_declines(self):
        """None, not 0.0. There is no boundary behind the first one, so the
        button has nowhere to go and must not seek -- the same answer
        forward gives at the last one.

        This is not cosmetic. The old 0.0 seed meant back ALWAYS issued a
        seek, and a redundant `seek 0 absolute+exact` at the head of a file
        is what made the buttons advance the queue: mpv answered it with an
        immediate EOF and the shim's finished_callback started the next
        episode. Predates this branch -- master's hud._chapter_jump seeds
        the same 0.0."""
        self.assertIsNone(self.target(1.0, -1))
        self.assertIsNone(self.target(0.0, -1))

    def test_back_still_restarts_the_chapter_you_are_in(self):
        """The grace only reaches backwards two seconds; ten seconds into
        the first chapter there IS somewhere to go, and it is 0.0."""
        self.assertEqual(self.target(10.0, -1), 0.0)

    def test_forward_takes_the_next_boundary(self):
        self.assertEqual(self.target(50.0, 1), 80.0)

    def test_forward_from_the_last_chapter_has_nowhere_to_go(self):
        """None, not the end of the file: the caller does nothing rather
        than seeking to the credits."""
        self.assertIsNone(self.target(90.0, 1))

    def test_landing_on_a_boundary_does_not_seek_to_where_you_are(self):
        self.assertEqual(self.target(40.0, 1), 80.0)

    def test_there_is_no_dead_zone_before_a_boundary(self):
        """`> pos + 0.5` meant the last half second of every chapter was a
        stretch where the forward button did nothing at all -- half a second
        of real playback, and the reason it reads as "the button sometimes
        doesn't work". A position from mpv is a float and is never exactly a
        boundary, so `> pos` covers the equality case on its own."""
        self.assertEqual(self.target(39.6, 1), 40.0)
        self.assertEqual(self.target(39.999, 1), 40.0)

    def test_a_file_with_no_chapters_answers_nothing_in_either_direction(self):
        """Back used to answer 0.0 here, so a chapter button on a file with
        no chapters restarted the film."""
        from jellyfin_mpv_shim.player import chapter_target
        self.assertIsNone(chapter_target([], 10.0, 1))
        self.assertIsNone(chapter_target([], 10.0, -1))

    def test_a_negative_first_chapter_is_clamped_to_zero(self):
        """#614, and the whole of it. Matroska start-time offsets put the
        first chapter at a fractionally negative timestamp -- -0.005 on the
        episode this was reported against -- and mpv reads a NEGATIVE
        absolute seek as the end of the file, not as 0. So "previous
        chapter" seeked to EOF and the shim's EOF observer started the next
        episode.

        Measured against mpv v0.41.0: `seek -0.005 absolute+exact` on a 30s
        file lands at 29.96 with eof-reached true."""
        from jellyfin_mpv_shim.player import chapter_target
        chapters = [{"time": -0.005}, {"time": 40.0}, {"time": 80.0}]
        self.assertEqual(chapter_target(chapters, 9.468, -1), 0.0)
        self.assertEqual(chapter_target(chapters, 50.0, -1), 40.0)
        # forward is unaffected -- it only ever returns a boundary > pos
        self.assertEqual(chapter_target(chapters, 9.468, 1), 40.0)


class TestNegativeAbsoluteSeekIsClamped(unittest.TestCase):
    """seek() is the choke point, because chapter_target is not the only
    thing that hands it a raw chapter timestamp: the HUD's chapter PICKER
    seeks to chs[i]["time"] directly, so selecting the first chapter of the
    same file reproduced #614 on its own."""

    def _pm(self):
        import threading

        class FakePlayer:
            playback_abort = False
            def __init__(self): self.cmds = []
            def command(self, *a): self.cmds.append(a)

        pm = PlayerManager.__new__(PlayerManager)
        pm._start_in_progress = False
        pm._lock = threading.RLock()
        pm._player = FakePlayer()
        pm.syncplay = type("S", (), {"is_enabled": lambda self: False})()
        pm.timeline_handle = lambda: None
        pm.push_playstate = lambda: None
        return pm

    def test_negative_absolute_seek_becomes_zero(self):
        pm = self._pm()
        PlayerManager.seek(pm, -0.005, absolute=True)
        self.assertEqual(pm._player.cmds, [("seek", 0.0, "absolute+exact")])

    def test_a_normal_absolute_seek_is_untouched(self):
        pm = self._pm()
        PlayerManager.seek(pm, 42.5, absolute=True)
        self.assertEqual(pm._player.cmds, [("seek", 42.5, "absolute+exact")])

    def test_a_relative_seek_may_still_be_negative(self):
        """The HUD's back-10 button, and every keyboard seek: a negative
        RELATIVE offset is the ordinary way to go backwards and must not be
        clamped."""
        pm = self._pm()
        PlayerManager.seek(pm, -10, absolute=False)
        self.assertEqual(pm._player.cmds, [("seek", -10)])


class TestMouseChapterNavIsOptional(unittest.TestCase):
    """#614: the thumb buttons are easy to hit by accident on some mice, so
    this is opt-in even though most players bind them."""

    def test_it_is_off_by_default(self):
        self.assertFalse(settings.mouse_chapter_nav)

    def test_the_binding_is_behind_the_setting(self):
        import inspect

        src = inspect.getsource(PlayerManager._bind_mpv_handlers)
        self.assertIn("settings.mouse_chapter_nav", src)
        self.assertIn("MBTN_BACK", src)
        self.assertIn("MBTN_FORWARD", src)


class TestNoPlayerControls(unittest.TestCase):
    """#615: "no controls" is a Player Controls Style, not a switch beside
    it. The old `enable_osc` only ever reached mpv's own OSC, so it did
    nothing under the default style and then silently blanked the controls
    if you later chose the mpv one."""

    def _pm(self, style):
        pm = PlayerManager.__new__(PlayerManager)
        pm._start_in_progress = False
        pm._osc_style_resolved = style
        return pm

    def test_every_other_style_has_controls(self):
        for style in ("mpvtk", "mpv", "default"):
            self.assertTrue(self._pm(style).osc_enabled, style)

    def test_none_does_not(self):
        self.assertFalse(self._pm("none").osc_enabled)

    def test_the_hud_declines_to_engage(self):
        from jellyfin_mpv_shim.mpvtk_browser.gateway.hud import HudMixin
        import jellyfin_mpv_shim.player as player_mod

        gw = HudMixin()
        with mock.patch.object(player_mod, "playerManager",
                               self._pm("none")):
            self.assertFalse(gw.use_hud())
        with mock.patch.object(player_mod, "playerManager",
                               self._pm("mpvtk")):
            self.assertTrue(gw.use_hud())


    def test_the_setting_is_gone_rather_than_migrated(self):
        self.assertFalse(hasattr(settings, "enable_osc"))


class ResumingIntoAnIntroDoesNotSkipItTest(unittest.TestCase):
    """Reported: "If the video is quit and resumed while inside an intro, it
    skips it on open without user input."

    `_on_seeking` reads any forward seek made while `is_in_intro` as the user
    asking to skip -- that is what `skip_intro_on_seek` is. The resume seek on
    a fresh start is a forward seek, and it never claimed the exemption that
    the UI's own seeks have, so the segment was skipped before the user had
    touched anything.

    A method rather than two statements at the call site: the claim and the
    seek have to stay together, and a name is what stops the next edit
    separating them.
    """

    def _pm(self):
        pm = PlayerManager.__new__(PlayerManager)
        pm._start_in_progress = False
        pm._player = _Player()
        pm.do_not_handle_pause = False
        pm.is_in_intro = True
        pm.playback_time_before_seek = None
        pm.last_seek = None
        pm._last_ui_seek_time = 0.0
        pm._load_failed = threading.Event()
        pm.skips = []
        pm.skip_intro = lambda: pm.skips.append(1)
        pm.syncplay = type("S", (), {"is_enabled": staticmethod(
            lambda: False)})()
        return pm

    def _seek_round_trip(self, pm, before, after):
        """mpv reports a seek as `seeking` true then false."""
        pm._player.playback_time = before
        pm._on_seeking("seeking", True)
        pm._player.playback_time = after
        pm._on_seeking("seeking", False)

    def test_a_resume_into_an_intro_leaves_it_alone(self):
        from jellyfin_mpv_shim.conf import settings

        pm = self._pm()
        with mock.patch.object(settings, "skip_intro_on_seek", True):
            pm._apply_resume_offset(30.0)
            self._seek_round_trip(pm, 0.0, 30.0)
        self.assertEqual(pm._player.playback_time, 30.0,
                         "the resume did not seek at all")
        self.assertEqual(pm.skips, [],
                         "resuming inside an intro skipped it with no input")

    def test_a_real_forward_seek_still_skips(self):
        """The control. The feature is the whole point of the setting, and a
        fix that exempted every seek would switch it off."""
        from jellyfin_mpv_shim.conf import settings

        pm = self._pm()
        with mock.patch.object(settings, "skip_intro_on_seek", True):
            self._seek_round_trip(pm, 10.0, 40.0)
        self.assertEqual(pm.skips, [1], "a user forward seek did not skip")

    def test_the_setting_still_governs(self):
        from jellyfin_mpv_shim.conf import settings

        pm = self._pm()
        with mock.patch.object(settings, "skip_intro_on_seek", False):
            self._seek_round_trip(pm, 10.0, 40.0)
        self.assertEqual(pm.skips, [])


class _PropertyUnavailable(AttributeError):
    """python-mpv's `PropertyUnavailableError`, whose base class is the whole
    mechanism: `MPV.__setattr__` catches `AttributeError`."""


class _ShadowingPlayer:
    """python-mpv's write contract -- the field this test is named after.

    A write mpv cannot deliver raises out of `_set_property`, and
    `MPV.__setattr__` catches `AttributeError` and falls through to
    `object.__setattr__`. `__getattr__` is only consulted when normal lookup
    fails, so the attribute left behind wins every later read for the life of
    the process -- a later *successful* write does not clear it (measured
    against python-mpv 1.0.8). A stand-in that merely recorded writes would
    make that unreachable while reporting a pass.
    """

    def __init__(self):
        object.__setattr__(self, "_mpv", {"playback-time": None})
        object.__setattr__(self, "loaded", False)
        object.__setattr__(self, "commands", [])

    # On the class, so neither goes through __getattr__ as a property read.
    def observe_property(self, name, handler):
        pass

    def unobserve_property(self, name, handler):
        pass

    def __setattr__(self, name, value):
        try:
            if not self.loaded:
                raise _PropertyUnavailable("mpv property is not available", -10)
            self._mpv[name.replace("_", "-")] = value
        except AttributeError:
            object.__setattr__(self, name, value)

    def __getattr__(self, name):
        try:
            return self._mpv[name.replace("_", "-")]
        except KeyError:
            raise AttributeError(name)

    def command(self, name, *args):
        self.commands.append((name, *args))
        if name != "set":
            return
        prop, value = args
        # **The field this fake did not model, and it cost a real bug.** mpv's
        # `set` takes its value as a STRING: python-mpv coerces one, and
        # python-mpv-jsonipc puts the raw JSON on the socket and gets back
        # `MPVError: invalid parameter`. Measured on both against mpv 0.41 --
        # so a stand-in that accepted a float passed while the external
        # backend resumed nothing at all, and only an e2e leg on that backend
        # noticed.
        if not isinstance(value, str):
            raise ValueError("mpv's `set` wants a string, got %r" % (value,))
        if not self.loaded:
            # Measured: -12, as a `SystemError`, which is not in _mpv_errors.
            raise SystemError("Error running mpv command", -12, (name, *args))
        # Takes a string and answers with a number, as mpv does. A fake that
        # echoed the string back would turn every position comparison in this
        # suite into a string comparison and hide the type at the seam.
        try:
            self._mpv[prop] = float(value)
        except ValueError:
            self._mpv[prop] = value


class AResumeThatCannotSeekLeavesNoShadowTest(unittest.TestCase):
    """#761/#765: playback can end between the duration gate and the resume
    seek, and the write that lands then is not merely lost.

    It becomes a Python attribute on the player object, which every later read
    gets instead of mpv's own position for the rest of the session --
    `_check_stalled_finish` then reads a file parked at the resume offset and
    advances the queue on a timer. The reporters saw episodes skipping
    themselves; the logs blamed the server.
    """

    def setUp(self):
        # The dead file never starts playback, so the resume's wait for it
        # runs to its timeout before trying the seek; keep that short.
        for target, name, value in (
                (player_module, "RESUME_READY_TIMEOUT", 0.2),
                (mpv_events, "POLL_INTERVAL_SECS", 0.01)):
            patcher = mock.patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def _pm(self, loaded):
        pm = PlayerManager.__new__(PlayerManager)
        pm._start_in_progress = False
        pm._player = _ShadowingPlayer()
        object.__setattr__(pm._player, "loaded", loaded)
        if loaded:
            pm._player._mpv["playback-time"] = 0.0   # playback has started
        pm.last_seek = None
        pm._last_ui_seek_time = 0.0
        pm._load_failed = threading.Event()
        return pm

    def test_a_resume_onto_a_dead_file_does_not_pin_the_position(self):
        pm = self._pm(loaded=False)

        # Raising is the other way to lose the rest of _play_media: this runs
        # in its tail, ahead of send_timeline_initial.
        pm._apply_resume_offset(1079.0)

        self.assertNotIn("playback_time", pm._player.__dict__,
                         "the failed write left a shadow on the player")
        object.__setattr__(pm._player, "loaded", True)
        # A string, because that is what mpv's `set` takes and what the shim
        # now sends -- see `_ShadowingPlayer.command`.
        pm._player.command("set", "playback-time", "3.0")
        self.assertEqual(pm._player.playback_time, 3.0,
                         "a position read did not reach mpv")

    def test_a_resume_that_can_seek_still_seeks(self):
        """The control: the fix must not cost the resume itself."""
        pm = self._pm(loaded=True)

        pm._apply_resume_offset(30.0)

        self.assertEqual(pm._player.playback_time, 30.0)


class TestMediaSegmentTypes(unittest.TestCase):
    """#575: intros and credits were two pairs of booleans; the server
    publishes five kinds of segment and jellyfin-web offers three actions
    for each."""

    def test_every_type_has_a_setting_and_an_action(self):
        from jellyfin_mpv_shim import conf

        for seg_type, key in conf.SEGMENT_SETTINGS.items():
            with self.subTest(seg_type):
                self.assertTrue(hasattr(settings, key))
                self.assertIn(conf.segment_action(seg_type),
                              conf.SEGMENT_ACTIONS)

    def test_intros_and_credits_still_ask_by_default(self):
        self.assertEqual(settings.segment_intro, "ask")
        self.assertEqual(settings.segment_outro, "ask")

    def test_the_new_three_are_off_by_default(self):
        """A segment skipped out from under you is worse than one you have
        to skip yourself, and these are far less common."""
        for key in ("segment_commercial", "segment_preview",
                    "segment_recap"):
            self.assertEqual(getattr(settings, key), "off", key)

    def test_an_unknown_type_is_left_alone(self):
        """A newer server, or a hand-edited value. Skipping something we
        cannot name is the one unrecoverable answer."""
        from jellyfin_mpv_shim import conf

        self.assertEqual(conf.segment_action("Unknown"), "off")
        self.assertEqual(conf.segment_action("SomethingNew"), "off")

    def test_only_wanted_types_are_requested(self):
        from jellyfin_mpv_shim import conf

        with mock.patch.object(settings, "segment_intro", "ask"), \
                mock.patch.object(settings, "segment_outro", "off"), \
                mock.patch.object(settings, "segment_recap", "always"):
            self.assertEqual(sorted(conf.wanted_segment_types()),
                             ["Intro", "Recap"])
            self.assertTrue(conf.any_segment_wanted())

    def test_nothing_wanted_means_no_request_at_all(self):
        from jellyfin_mpv_shim import conf

        patches = [mock.patch.object(settings, k, "off")
                   for k in conf.SEGMENT_SETTINGS.values()]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.assertFalse(conf.any_segment_wanted())
        self.assertEqual(conf.wanted_segment_types(), [])

    def test_each_type_names_itself_in_its_labels(self):
        """"Skip Recap" is not "Skip Intro" -- and whole phrases, because a
        language that inflects the verb with its object cannot fix a
        sentence assembled after translation."""
        from jellyfin_mpv_shim.media import segment_labels

        seen = {t: segment_labels(t)[0]
                for t in ("Intro", "Outro", "Commercial", "Preview", "Recap")}
        self.assertEqual(len(set(seen.values())), 5, seen)
        # An unknown type still has something to put on the button.
        self.assertTrue(segment_labels("Whatever")[0])


class TestSegmentSettingsMigration(unittest.TestCase):
    """The four booleans carried a real choice, so unlike the other
    migrations this one is about preserving it rather than overriding it."""

    def _migrated(self, **old):
        from jellyfin_mpv_shim.conf import Settings

        cfg = Settings()
        cfg.config_version = 1
        cfg._migrate(old)
        return cfg

    def test_always_wins_over_ask(self):
        cfg = self._migrated(skip_intro_always=True, skip_intro_enable=True)
        self.assertEqual(cfg.segment_intro, "always")

    def test_ask_carries_over(self):
        cfg = self._migrated(skip_credits_always=False,
                             skip_credits_enable=True)
        self.assertEqual(cfg.segment_outro, "ask")

    def test_off_carries_over(self):
        cfg = self._migrated(skip_intro_always=False,
                             skip_intro_enable=False,
                             skip_credits_always=False,
                             skip_credits_enable=False)
        self.assertEqual(cfg.segment_intro, "off")
        self.assertEqual(cfg.segment_outro, "off")

    def test_a_config_without_the_old_keys_keeps_the_defaults(self):
        cfg = self._migrated()
        self.assertEqual(cfg.segment_intro, "ask")
        self.assertEqual(cfg.segment_outro, "ask")

    def test_a_quoted_boolean_is_read_the_way_the_schema_read_it(self):
        """The keys being migrated were declared `bool`, which in this
        schema means adv_bool -- and adv_bool says the STRINGS "false"/"no"/
        "0"/"off" are False while Python's bool() says all four are True.

        A hand-edited or templated conf.json that quotes its booleans would
        otherwise migrate "skip_intro_always": "false" to `always`: silently
        skipping intros for someone who had asked to be prompted, with the
        source keys dropped on the next save so the evidence goes too.
        """
        for false_ish in ("false", "no", "0", "off", "False", False, 0):
            with self.subTest(value=false_ish):
                cfg = self._migrated(skip_intro_always=false_ish,
                                     skip_intro_enable="true")
                self.assertEqual(cfg.segment_intro, "ask",
                                 "%r read as always" % (false_ish,))
                cfg = self._migrated(skip_intro_always=false_ish,
                                     skip_intro_enable=false_ish)
                self.assertEqual(cfg.segment_intro, "off",
                                 "%r read as ask" % (false_ish,))

    def test_a_quoted_true_still_migrates(self):
        """The other direction, or the check above is just a way of never
        migrating anything."""
        cfg = self._migrated(skip_intro_always="true")
        self.assertEqual(cfg.segment_intro, "always")
        cfg = self._migrated(skip_credits_enable="yes")
        self.assertEqual(cfg.segment_outro, "ask")

    def test_it_stamps_the_version_so_it_runs_once(self):
        from jellyfin_mpv_shim.conf import CONFIG_VERSION

        cfg = self._migrated(skip_intro_enable=False)
        self.assertEqual(cfg.config_version, CONFIG_VERSION)


class LoopFileNeverOutlivesAudioTest(unittest.TestCase):
    """`loop-file` is a global mpv option that outlives the item it was set
    for (docs/mpv-backends.md), and only audio may loop.

    It used to be written at the very end of `_play_media` -- past the
    `if not loaded: return` that a failed start takes. So a video whose load
    failed kept whatever the previous item had set, and if that was a track
    playing under repeat-one it stayed "inf". Setting it before mpv is handed
    the file means a video cannot inherit a loop however the start ends.
    """

    #: Needles are the STATEMENTS, with their indentation -- not bare
    #: substrings. The prose around this code names `if not loaded:` and
    #: `loop-file`, so a looser match found the comment instead of the line
    #: and the test measured the wording rather than the order.
    WRITE = "\n            self._player.loop_file ="
    PLAY = "\n                self._player.play(self.url)"
    RETURN = "\n        if not loaded:"

    def _src(self):
        import inspect

        from jellyfin_mpv_shim import player as player_mod

        src = inspect.getsource(player_mod.PlayerManager._play_media)
        for needle in (self.WRITE, self.PLAY, self.RETURN):
            self.assertIn(needle, src,
                          "the statement this test orders has moved or been "
                          "reworded; the ordering is the point, so re-anchor "
                          "it rather than deleting the test")
        return src

    def test_it_is_neutralised_before_mpv_opens_the_file(self):
        src = self._src()
        self.assertLess(
            src.index(self.WRITE), src.index(self.PLAY),
            "loop-file is written after mpv has the file, so a video can "
            "start under a loop inherited from the previous item")

    def test_it_is_neutralised_before_a_failed_load_can_return(self):
        """The half that actually bit: the early return, not the play call."""
        src = self._src()
        self.assertLess(
            src.index(self.WRITE), src.index(self.RETURN),
            "a failed load returns before loop-file is written, leaving the "
            "previous item's value set")

    def test_the_audio_test_does_not_depend_on_mpv_state(self):
        """`_current_is_audio` reads the ITEM, not mpv's track list, which is
        what lets the write happen before anything has been demuxed. If it
        ever starts asking mpv, the write above has to move back."""
        from jellyfin_mpv_shim.player import PlayerManager

        pm = PlayerManager.__new__(PlayerManager)
        pm._start_in_progress = False
        pm._video = type("V", (), {"item": {"Type": "Episode",
                                            "MediaType": "Video"}})()
        self.assertFalse(pm._current_is_audio())
        pm._video = type("V", (), {"item": {"Type": "Audio",
                                            "MediaType": "Audio"}})()
        self.assertTrue(pm._current_is_audio())

    def test_the_decision_is_about_the_INCOMING_item(self):
        """The half the ordering tests above cannot see.

        The write happens before `self._video = video`, so asking the player
        answers about the OUTGOING item: a film started after a track under
        repeat-one got loop-file "inf" -- the exact case the write exists to
        prevent -- and the first track after a film got "no", so repeat-one
        silently did nothing. Asserting the ORDER of the statements, and that
        `_current_is_audio` reads metadata, both pass against that.
        """
        from jellyfin_mpv_shim.player import PlayerManager, _item_is_audio

        pm = PlayerManager.__new__(PlayerManager)
        pm._start_in_progress = False
        audio = type("V", (), {"item": {"Type": "Audio",
                                        "MediaType": "Audio"}})()
        film = type("V", (), {"item": {"Type": "Movie",
                                       "MediaType": "Video"}})()

        # The player still holds the track; the film is what is starting.
        pm._video = audio
        self.assertTrue(pm._current_is_audio())
        self.assertFalse(
            _item_is_audio(film),
            "the loop decision would be made from the outgoing track, so a "
            "film started under repeat-one loops")
        pm._video = film
        self.assertTrue(
            _item_is_audio(audio),
            "the first track after a film would not loop under repeat-one")

    def test_the_write_asks_about_the_incoming_video(self):
        """...and the production line actually uses it."""
        import inspect

        from jellyfin_mpv_shim import player as player_mod

        src = inspect.getsource(player_mod.PlayerManager._play_media)
        write = src[src.index("self._player.loop_file"):][:220]
        self.assertIn("_item_is_audio(video)", write,
                      "the loop-file write asks the player, which still holds "
                      "the previous item at this point in the start")


class AScriptMessageNeverWaitsOnThePlayerLockTest(unittest.TestCase):
    """`script_message` is one mpv command and must not wait for `_lock`.

    It did, and `_lock` is held for the whole of a playback start (up to
    playback_timeout on a stream that will not open). The browser reaches
    it from inside `on_playstate` -- the handoff's on_browse_leave and
    on_browse_enter both go through enable_osc -- so the thread delivering
    a playstate stalled for the start, and a second playstate thread ran
    ahead of it: on jsonipc the HUD engaged, then the late handoff reset it
    off and on, and an ENTER in that gap was lost (register, 2026-09-27).
    A lock held across on_playstate deadlocked the same way that morning.
    """

    def test_it_returns_while_another_thread_holds_the_lock(self):
        import threading

        pm = PlayerManager.__new__(PlayerManager)
        pm._start_in_progress = False
        pm._lock = threading.RLock()
        pm._mpv_alive = True
        sent = []

        class _Mpv:
            def command(self, *args):
                sent.append(args)

        pm._player = _Mpv()
        held, release = threading.Event(), threading.Event()

        def hold():
            with pm._lock:
                held.set()
                release.wait(10)

        holder = threading.Thread(target=hold)
        holder.start()
        self.assertTrue(held.wait(5))
        try:
            done = threading.Event()
            worker = threading.Thread(
                target=lambda: (pm.script_message("osc-visibility", "never"),
                                done.set()))
            worker.start()
            self.assertTrue(done.wait(2),
                            "script_message waited for the player lock")
            self.assertEqual([("script-message", "osc-visibility", "never")],
                             sent)
        finally:
            release.set()
            holder.join(10)


class _Item(_Video):
    def __init__(self, item_id, item):
        super().__init__(item)
        self.item_id = item_id


class PlaystatesReachTheBrowserInOrderTest(unittest.TestCase):
    """push_playstate -> the relay -> the browser, wired as ui.py wires it.

    Each state is read when the relay delivers it, so nothing delivered can
    be older than something delivered before it. Plan §2,
    .git/triage/2026-11-08-open-items-review-d."""

    def setUp(self):
        from jellyfin_mpv_shim.mpvtk_browser.app import MpvtkBrowser
        from tests._shell_harness import FakeController, FakeSource

        pm = self.pm = PlayerManager.__new__(PlayerManager)
        pm._start_in_progress = False
        pm._video = None
        pm._player = _Player()
        pm._hud_skip = None
        pm.repeat_mode = "none"
        ctl = FakeController()
        ctl.playing_item_id = lambda: getattr(pm._video, "item_id", None)
        ctl.refresh_playstate = pm.push_playstate
        self.b = MpvtkBrowser(app=None, source=FakeSource(), controller=ctl)
        # Its daemons (the now-playing ticker) outlive the test otherwise.
        self.addCleanup(self.b.shutdown)
        self.b._browsing = True
        pm.on_playstate = self.b.on_playstate          # ui.py's wiring
        self.addCleanup(self.stop_relay)

    def stop_relay(self):
        relay = self.pm._playstate_relay
        if relay is not None:
            relay.stop()

    def play(self, item_id, item=MOVIE):
        self.pm._video = _Item(item_id, item)
        self.pm.push_playstate()

    def stop(self):
        self.pm._video = None           # every explicit stop clears it first
        self.pm.push_playstate(stopped=True)

    def drain(self):
        relay = self.pm._playstate_relay
        if relay is not None:
            self.assertTrue(relay.flush(5), "the relay never delivered")

    def intercept(self, fn):
        """Put ``fn(state)`` in front of the browser; it forwards."""
        real = self.pm.on_playstate
        self.pm.on_playstate = lambda state: (fn(state), real(state))

    def test_a_stale_stopped_playstate_does_not_reopen_the_library(self):
        """F1: a stop read before the next item, delivered after it, put the
        library back over the item that was playing."""
        self.play("v1")
        self.drain()
        self.assertFalse(self.b._browsing)
        held, release = threading.Event(), threading.Event()

        def hold_the_stop(state):
            if state.get("stopped") and not held.is_set():
                held.set()
                release.wait(5)

        self.intercept(hold_the_stop)
        stopper = threading.Thread(target=self.stop)
        stopper.start()
        self.assertTrue(held.wait(5), "the stop was never delivered")
        self.play("v2")
        release.set()
        stopper.join(5)
        self.drain()
        self.assertFalse(self.b._browsing,
                         "a stop from before v2 put the library back over it")

    def test_the_last_state_delivered_is_the_players_state(self):
        """Pushes from three threads across a stop and a start, five rounds:
        whatever arrives in between, the last word is what the player holds
        after the last push. A stop slow to deliver is the forced delay."""
        delivered = []

        def slow_stops(state):
            if state.get("stopped"):
                time.sleep(0.03)
            delivered.append(state)

        self.intercept(slow_stops)
        for n in range(5):
            item_id = "v%d" % n
            stopped = threading.Event()
            threads = [
                threading.Thread(target=lambda e=stopped: (self.stop(),
                                                           e.set())),
                threading.Thread(target=lambda i=item_id, e=stopped: (
                    e.wait(5), self.play(i))),
                # The 1 s ticker, faster: its pushes come after the stop
                # was pushed and, at 30 ms a stop, before it is delivered.
                threading.Thread(target=lambda e=stopped: [e.wait(5)] + [
                    (self.pm.push_playstate(), time.sleep(0.002))
                    for _ in range(5)]),
            ]
            for t in threads:
                t.start()
            for t in threads:
                t.join(5)
            self.drain()
            last = delivered[-1]
            held = self.pm._video
            self.assertEqual(
                (held is None, getattr(held, "item_id", None)),
                (bool(last.get("stopped")), last.get("id")),
                "round %d ended on a state older than the player's" % n)
            self.assertEqual(item_id, getattr(held, "item_id", None))
            self.assertFalse(self.b._browsing)

    def test_a_queue_transition_delivers_no_stop_once_the_next_item_is_live(
            self):
        """mpv aborts the old file while the next loads, which reads as
        stopped. A read that happens after the next item is live is not."""
        self.play("v1")
        self.drain()
        delivered, held, release = [], threading.Event(), threading.Event()

        def hold_the_first(state):
            if not held.is_set():
                held.set()
                release.wait(5)
            delivered.append(state)

        self.intercept(hold_the_first)
        self.pm.push_playstate()                     # a tick, held
        self.assertTrue(held.wait(5))
        self.pm._player.playback_abort = True        # the transition
        self.pm.push_playstate()
        self.pm._video = _Item("v2", MOVIE)
        self.pm._player.playback_abort = False
        self.pm.push_playstate()
        release.set()
        self.drain()
        self.assertEqual([], [s for s in delivered[1:] if s.get("stopped")])
        self.assertEqual("v2", delivered[-1].get("id"))

    def test_a_song_arriving_mid_yield_waits_for_it(self):
        """A film's yield and the next song's return to the library must
        not run at the same time: their mpv writes interleave. Through
        push_playstate they take turns, and the library comes back last."""
        ctl = self.b.controller
        calls, inside = [], []
        song_sent = threading.Event()

        def leave():                          # the film's yield, in progress
            inside.append("leave")
            calls.append(("leave", len(inside)))
            self.play("a1", SONG)             # the player has moved on
            song_sent.set()
            time.sleep(0.2)                   # long enough to be overlapped
            inside.remove("leave")

        def enter(page=True):
            calls.append(("enter", len(inside)))

        ctl.on_browse_leave = leave
        ctl.on_browse_enter = enter
        self.play("v1")
        self.assertTrue(song_sent.wait(2))
        self.drain()
        self.drain()            # the song's own delivery, queued mid-yield
        self.assertTrue(self.b._browsing,
                        "the library never came back for the song")
        names = [c for c, _n in calls]
        self.assertEqual((1, 1), (names.count("leave"), names.count("enter")),
                         names)
        self.assertLess(names.index("leave"), names.index("enter"), names)
        self.assertEqual(0, dict(calls)["enter"],
                         "the song's return to the library ran inside the "
                         "film's yield")
