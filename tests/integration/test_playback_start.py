"""What happens between ``play()`` and playing, driven against a fake mpv.

None of this could be asserted before, and the reason is worth stating: the
load wait is ``mpv_events.wait_property``, which calls
``unbind_property_observer`` on its way out -- and ``FakeMPV`` did not have
one. Every fake-backed load therefore raised AttributeError from inside
``_play_media``, so nothing in this suite had ever completed a start. The
real-mpv leg covers the happy path, which is why the hole went unnoticed;
what a real mpv *cannot* be asked for is the three ways a start fails. It
will not time out on demand, will not refuse a file at a chosen moment, and
cannot be cancelled at the instant the duration lands.

Those four outcomes are asserted as four, because they are not one failure
with three messages. A timeout offers a retry, a refusal offers a retry with
a cause, and a cancellation must offer **nothing** -- the user already moved
on, and a dialog about the film they just dismissed is the bug that
separation exists to prevent.

The rest of the module covers the other paths the same gap had closed: the
window geometry the shim re-arms before every load, and the chapters and
seekable ranges the now-playing bar draws. Every one of those reads sits
inside a broad ``except Exception``, so a fake missing the property did not
fail the test -- it took the "mpv would not answer" branch and left the
assertion looking satisfied.
"""

import contextlib
import os
import sys
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
# ...and the repo root. Run as a script -- which the __main__ block at the
# bottom invites -- `sys.path[0]` is this directory and the root is on the
# path nowhere, so `jellyfin_mpv_shim` resolves to whatever is pip-installed:
# silently, and it *runs*, against the previous release. Measured once as a
# renderer.lua from a fortnight ago failing a test about this tree.
# run_integration.py is unaffected (it spawns -m unittest with cwd=root).
sys.path.insert(0, os.path.dirname(os.path.dirname(
    os.path.dirname(os.path.abspath(__file__)))))
import _harness as h  # noqa: E402

import jellyfin_mpv_shim.mpv_events as mpv_events  # noqa: E402

player_module = h.import_player_with_fake_mpv()


def make_video(**kw):
    """A video complete enough for ``_play_media`` to run start to finish.

    The state-machine module's ``FakeVideo`` covers the finish path; a start
    reads three more things off it. Kept here rather than added there so the
    two modules' stand-ins stay answerable to the paths they are used on.
    """
    from tests.integration.test_player_state_machine import FakeVideo

    video = FakeVideo(**kw)
    video.item = {"MediaType": "Video"}
    video.get_proper_title = lambda: "A Title"
    video.get_current_streams = lambda: (None, None)
    return video


def build(test, **player_kw):
    pm = h.build_player(player_module, test=test, **player_kw)
    pm.action_trigger = threading.Event()
    pm.timeline_trigger = threading.Event()
    return pm


def answer_duration(test, pm, value=100.0):
    """mpv reporting a duration, once the start that comes next is waiting
    for one. Sooner, the wait takes it for the previous file's."""
    def answer():
        deadline = time.monotonic() + 10
        while not pm._player._property_observers.get("duration"):
            if over.wait(0.005) or time.monotonic() > deadline:
                return
        pm._player.fire_property("duration", value)
    over = threading.Event()
    test.addCleanup(over.set)
    threading.Thread(target=answer, daemon=True).start()


def start_media(test, video=None, prepare=None, **settings_kw):
    """Run `_play_media` start to finish and return the player.

    `test` is only for `addCleanup` on the thread that answers the load
    gate's wait for a duration — without it a failing assertion leaves it
    behind. `prepare` runs against the player before the start, for
    the collaborators a built one does not have (the trickplay worker).
    Module-level rather than a method because both the ordering claims and
    the trickplay arm are about what one start did.
    """
    pm = build(test=test)
    if prepare is not None:
        prepare(pm)
    answer_duration(test, pm)
    with mock.patch.object(player_module.settings, "playback_timeout", 2):
        with contextlib.ExitStack() as stack:
            for key, value in settings_kw.items():
                stack.enter_context(
                    mock.patch.object(player_module.settings, key, value))
            pm._play_media(video or make_video(),
                           "http://example.invalid/s.mkv",
                           is_initial_play=True)
    return pm


class LoadOutcomeTest(unittest.TestCase):
    """The four ways ``_play_media`` can end, told apart by what each leaves
    behind for the user: the video, the retry, and the error notice."""

    def setUp(self):
        self.pm = build(test=self)
        self.notices = []
        # The one collaborator that has to be watched rather than inferred:
        # a timeout and a refusal both stop playback and both stash a retry,
        # and `timed_out` is the only thing that differs.
        self.pm.on_start_ended = lambda info: (
            info["outcome"] == "failed" and self.notices.append(
                (info.get("detail"), info.get("timed_out"))))

    def _play(self, video, timeout=1):
        with mock.patch.object(player_module.settings,
                               "playback_timeout", timeout):
            self.pm._play_media(video, "http://example.invalid/s.mkv",
                                is_initial_play=True)

    def _during_load(self, action, delay=0.05):
        """Run ``action`` once the load wait is under way."""
        timer = threading.Timer(delay, action)
        timer.daemon = True
        timer.start()
        self.addCleanup(timer.cancel)

    def _answer_duration(self):
        """mpv reporting a duration, which is what "the file opened" means
        here -- the same property and the same route through the observer
        that a real load takes."""
        answer_duration(self, self.pm)

    def test_a_load_the_player_answers_starts_the_video(self):
        video = make_video()
        self._answer_duration()
        self._play(video)

        self.assertIs(self.pm._video, video)
        self.assertEqual(self.pm._player.played,
                         ["http://example.invalid/s.mkv"])
        self.assertIsNone(self.pm._failed_playback,
                          "a start that succeeded still offered a retry")
        self.assertEqual(self.notices, [])

    def test_a_load_nothing_answers_is_reported_as_a_timeout(self):
        video = make_video()
        self._play(video)          # no duration ever arrives

        self.assertIsNone(self.pm._video)
        self.assertEqual(self.pm._failed_playback, (video, 0),
                         "a timed-out start left nothing to retry")
        self.assertEqual(len(self.notices), 1)
        detail, timed_out = self.notices[0]
        self.assertTrue(timed_out)
        self.assertIsNone(detail, "a timeout has no cause to report")

    def test_a_load_mpv_refuses_is_reported_with_its_cause(self):
        video = make_video()
        # mpv failing the file: fast, and with something to say. The retry
        # is offered either way; what must differ is that the user is told
        # why rather than being left to conclude the app hung.
        #
        # Armed on a timer rather than up front because the start CLEARS
        # both on its way in -- a stale failure from the previous item must
        # not fail this one -- so a flag set beforehand is simply gone by
        # the time the wait begins.
        self._during_load(lambda: (
            setattr(self.pm, "_load_error_detail", "Unrecognized file format"),
            self.pm._load_failed.set()))
        self._play(video, timeout=30)

        self.assertIsNone(self.pm._video)
        self.assertEqual(self.pm._failed_playback, (video, 0))
        self.assertEqual(self.notices,
                         [("Unrecognized file format", False)])

    def test_a_cancelled_load_reports_nothing_and_offers_no_retry(self):
        video = make_video()
        # Through `cancel_load`, not by poking the flag it sets. The flag on
        # its own leaves the wait running: what makes the button work is
        # that it *also* trips the abort the end-file handler uses, and the
        # case worth cancelling is precisely the one where mpv would sit on
        # a stalled stream for the full timeout.
        self.pm._start_in_progress = True        # what play() sets
        self._during_load(self.pm.cancel_load)
        started = time.monotonic()
        self._play(video, timeout=30)
        elapsed = time.monotonic() - started

        self.assertIsNone(self.pm._video)
        self.assertIsNone(self.pm._failed_playback,
                          "a start the user abandoned still offered to "
                          "replay it")
        self.assertEqual(self.notices, [],
                         "the user was shown an error for a load they "
                         "cancelled themselves")
        self.assertLess(elapsed, 5.0,
                        "Cancel did not end the wait; it ran out the "
                        "playback timeout, which is the thing the button "
                        "exists to avoid")

    def test_a_successful_start_clears_the_retry_the_failure_left(self):
        """One play cannot see this.

        ``_failed_playback`` starts empty, so a success that never clears it
        is indistinguishable from one that does -- which is how the
        assertion in the happy-path test above passes against a player that
        does not clear it at all. What it costs is a Retry offering the film
        that failed an hour ago, on a player already playing something else.
        """
        self._play(make_video(item_id="doomed"))       # times out
        self.assertIsNotNone(self.pm._failed_playback)

        wanted = make_video(item_id="fine")
        self._answer_duration()
        self._play(wanted)

        self.assertIs(self.pm._video, wanted)
        self.assertIsNone(self.pm._failed_playback,
                          "a start that succeeded left the previous "
                          "failure's retry armed")

    def test_the_cancel_flag_does_not_survive_into_the_next_start(self):
        """A cancel is consumed by the start it cancels.

        One step cannot see this: the flag is read and cleared on the same
        path, so a version that left it set passes any single-play test and
        then refuses every subsequent play for the life of the process.
        """
        self.pm._start_in_progress = True
        self._during_load(self.pm.cancel_load)
        self._play(make_video(), timeout=30)

        wanted = make_video(item_id="second")
        self._answer_duration()
        self._play(wanted)

        self.assertIs(self.pm._video, wanted,
                      "a cancelled start poisoned the next one")


class StartOrderTest(unittest.TestCase):
    """The order `_play_media` does things in, which is stated in its own
    comments and checked by nothing.

    Every one of these is a *sequence* claim, and until the fakes shared a
    journal there was no way to make one: the volume write and the play call
    landed in two different recorders on the same object, the menu's hide
    landed in a third on another object, and nothing could line them up.
    Asserted as subsequences, so adding a step to the start path cannot fail
    them -- see `tests/test_fake_journal.py`.
    """

    def _start(self, video=None, **settings_kw):
        return start_media(self, video, **settings_kw)

    def test_the_volume_is_applied_before_the_file_is_handed_over(self):
        """The persisted per-type volume, set *before* playback starts "so
        the track never briefly blares at the default while mpv
        probes/loads". Writing it afterwards still ends at the right volume,
        so every non-ordering assertion passes -- and the user still gets a
        second of the default one.

        The value is pinned as well as the position, and the two defaults
        are made to differ to do it: `music_volume` and `video_volume` are
        both 100 out of the box, so a version that read the wrong one wrote
        the same number and the journal could not tell.
        """
        pm = self._start(music_volume=40, video_volume=90)
        pm.journal.order("mpv.set:volume=90", "mpv.play")

    def test_a_song_gets_the_music_volume_and_a_film_the_video_one(self):
        """Which of the two, decided from the item about to play rather than
        from what is playing now -- there is nothing playing yet."""
        song = make_video(item_id="song")
        song.item = {"MediaType": "Audio", "Type": "Audio"}
        self._start(song, music_volume=40, video_volume=90).journal.happened(
            "mpv.set:volume=40")
        self._start(music_volume=40, video_volume=90).journal.happened(
            "mpv.set:volume=90")

    def test_the_menu_is_taken_down_before_the_file_is_handed_over(self):
        self._start().journal.order("menu.hide", "mpv.play")

    def test_the_window_geometry_is_armed_before_the_file_is_handed_over(self):
        """Re-arming is a no-op on a window that already has that size and a
        resize command on one that does not, so doing it after the file is
        loaded moves the window under the video that just started."""
        self._start().journal.order("mpv.set:geometry", "mpv.play")

    def test_the_load_wait_is_registered_after_the_file_and_taken_back(self):
        """Ordering *and* pairing in one claim: observing before the play
        would wait on the previous file's duration, and never unobserving is
        the leak `LoadObserverLeakTest` counts. The sequence says both."""
        self._start().journal.order("mpv.play", "mpv.observe:duration",
                                    "mpv.prop:duration", "mpv.unobserve:duration")

    def test_the_file_is_held_paused_until_the_start_is_finished(self):
        """#785: mpv plays from file-loaded, so a start that did not hold it
        paused ran the film under the loading screen for as long as the rest
        of the start took -- subtitle fetches, the resume seek."""
        pm = self._start()
        pm.journal.order("mpv.set:pause=True", "mpv.play",
                         "mpv.prop:duration", "mpv.set:force_media_title",
                         "mpv.set:pause=False")
        loaded = len(pm.journal.since("mpv.prop:duration").entries())
        after_play = pm.journal.since("mpv.play").entries()
        during = after_play[:len(after_play) - loaded]
        self.assertNotIn("mpv.set:pause=False", during,
                         "the hold was released before the file loaded")
        self.assertFalse(pm._player.pause, "the start ended still paused")

    def test_a_song_is_not_held(self):
        """Video only: audio has no loading screen to hide, and holding a
        track is a delay a listener hears. It still ends unpaused."""
        song = make_video(item_id="song")
        song.item = {"MediaType": "Audio", "Type": "Audio"}
        pm = self._start(song)
        pm.journal.since("mpv.prop:duration")      # the start did load
        pm.journal.never("mpv.set:pause=True")
        self.assertFalse(pm._player.pause)

    def test_no_playstate_is_reported_until_the_start_has_finished(self):
        """#785's hold made a mid-start snapshot say "paused": the
        now-playing bar appeared on it, and a SPACE pressed then was deferred
        behind the start's lock and toggled the released file back to paused
        (test_input_live's SpaceAndMuteAfterMusicTest, jsonipc). Three starts
        on one player, because a flag a start leaves set is the next start's
        bug."""
        pm = build(test=self)
        states = []
        pm.on_playstate = states.append
        # The timeline wake after update_subtitle_visuals is the real
        # mid-start push; stood in for here, where no timeline thread runs.
        real = pm.update_subtitle_visuals
        pm.update_subtitle_visuals = lambda: (real(), pm.push_playstate())
        for n in range(3):
            del states[:]
            pm._start_in_progress = True          # what play() sets
            # A new file's own duration: the fake keeps the last one, and
            # firing an unchanged value is not the change the load waits on.
            answer_duration(self, pm, 100.0 + n)
            with mock.patch.object(player_module.settings,
                                   "playback_timeout", 2):
                pm._play_media(make_video(item_id="v%d" % n),
                               "http://example.invalid/%d.mkv" % n,
                               is_initial_play=True)
            h.drain_playstates(pm)
            playing = [s for s in states if not s.get("stopped")]
            self.assertTrue(playing, "start %d reported nothing" % n)
            self.assertEqual([s["paused"] for s in playing],
                             [False] * len(playing),
                             "start %d reported itself paused: %r"
                             % (n, playing))

    def test_a_syncplay_start_has_finished_loading_before_the_group_ready(self):
        """On SyncPlay the start ends in `play_done()`, whose Ready is a
        blocking HTTP round trip. The file is loaded and held for the group
        by then: Cancel must not reach it, and a playstate pushed meanwhile
        is delivered rather than held as mid-start. Three starts, because a
        flag one start leaves set is the next one's bug."""
        pm = build(test=self)
        states = []
        pm.on_playstate = states.append
        pm.syncplay.join_group("g")
        during = []

        def play_done(*a, **_kw):
            pm.syncplay._note("play_done", a)
            del states[:]
            cancelled = pm.cancel_load()
            pm.push_playstate()
            h.drain_playstates(pm)
            during.append((cancelled, bool(states)))

        pm.syncplay.play_done = play_done
        for n in range(3):
            pm._start_in_progress = True          # what play() sets
            answer_duration(self, pm, 100.0 + n)
            with mock.patch.object(player_module.settings,
                                   "playback_timeout", 2):
                pm._play_media(make_video(item_id="v%d" % n),
                               "http://example.invalid/%d.mkv" % n,
                               is_initial_play=True)
            self.assertEqual((False, True), during[-1],
                             "start %d: (Cancel took it, playstate "
                             "delivered) during the Ready" % n)

    def test_the_title_is_set_only_once_the_file_has_loaded(self):
        """`force_media_title` is written after the duration arrives. Set it
        before and a load that times out leaves the failed item's name on a
        window showing nothing."""
        self._start().journal.order("mpv.prop:duration",
                                    "mpv.set:force_media_title")


class _RecordingTrickplay:
    """Stands in for the TrickPlay worker thread.

    Records the POSITION as well as the call: the window is centred on it,
    and "it fired" and "it fired at the right place" are different claims —
    a pump that fires with 0.0 for a resumed item loads the wrong end of the
    film and looks, to the viewer, exactly like a pump that never fired.
    """

    def __init__(self):
        self.fetched = []

    def fetch_thumbnails(self, position=0.0):
        self.fetched.append(position)

    def stop(self, join=True):
        pass

    def clear(self):
        pass


class TrickplayPumpTest(unittest.TestCase):
    """When the deferred tile fetch is allowed to start.

    It is deferred because the fetch is dozens of serial HTTP requests to
    the host mpv is streaming from, and issuing them while the demuxer is
    still opening the file starved the open (see `_pump_trickplay`). The
    signal was "core-idle false" alone — and mpv reports a PAUSED core as
    core-idle yes for as long as the pause lasts, so pausing in the first
    second meant the item never got scrub thumbnails at all. Nothing else
    re-arms it: the renderer's lazy re-ask only runs once a first window
    has arrived.
    """

    @staticmethod
    def _with_worker(pm):
        """The arm is `bool(self.trickplay and ...)`, so a player with no
        worker answers False for a reason that has nothing to do with the
        item -- and both arming tests would pass against any rule at all."""
        pm.trickplay = _RecordingTrickplay()

    def _armed(self, core_idle=True, paused=False, position=0.0):
        pm = build(test=self)
        pm.trickplay = _RecordingTrickplay()
        pm._trickplay_pending = True
        pm._player.core_idle = core_idle
        pm._player.pause = paused
        pm._player.playback_time = position
        return pm

    def test_a_pause_at_the_very_start_still_gets_its_thumbnails(self):
        """The reported case. `playback_time` is 0.0 and stays there, so a
        positive-position fallback does not rescue this either."""
        pm = self._armed(core_idle=True, paused=True, position=0.0)
        pm.update()
        self.assertEqual(pm.trickplay.fetched, [0.0],
                         "a viewer who paused got no scrub thumbnails")
        self.assertFalse(pm._trickplay_pending, "the arm was left set")

    def test_a_pause_partway_in_fetches_around_where_it_stopped(self):
        pm = self._armed(core_idle=True, paused=True, position=612.0)
        pm.update()
        self.assertEqual(pm.trickplay.fetched, [612.0],
                         "the window was not centred where playback is")

    def test_an_idle_core_that_is_not_paused_is_still_waited_for(self):
        """The guard the deferral exists for: core-idle with no pause is
        mpv still opening the file, which is the one moment the fetch must
        not compete with."""
        pm = self._armed(core_idle=True, paused=False)
        pm.update()
        self.assertEqual(pm.trickplay.fetched, [],
                         "the fetch raced the demuxer's open")
        self.assertTrue(pm._trickplay_pending,
                        "the arm was spent on a pass that fetched nothing")

    def test_a_running_core_fires_it(self):
        pm = self._armed(core_idle=False, position=3.0)
        pm.update()
        self.assertEqual(pm.trickplay.fetched, [3.0])

    def test_a_still_never_arms_it(self):
        """A photo is not audio, so it armed -- and then never fired,
        because `pause_stills` holds it paused. Now that a pause satisfies
        the gate it WOULD fire, so a slideshow would ask the server for a
        trickplay manifest per picture. A still has no timeline to scrub."""
        photo = make_video()
        photo.is_photo = True
        pm = start_media(self, photo, prepare=self._with_worker)
        self.assertFalse(pm._trickplay_pending,
                         "a still armed the scrub-thumbnail fetch")

    def test_a_film_does_arm_it(self):
        """...and the exclusion above is not switching the feature off."""
        pm = start_media(self, prepare=self._with_worker)
        self.assertTrue(pm._trickplay_pending,
                        "an ordinary video no longer arms the fetch")

    def test_it_fires_once_per_playback(self):
        """update() runs about once a second for the whole item; the arm is
        what keeps that from being a fetch a second."""
        pm = self._armed(core_idle=True, paused=True, position=5.0)
        for _ in range(4):
            pm.update()
        self.assertEqual(pm.trickplay.fetched, [5.0])


class LoadObserverLeakTest(unittest.TestCase):
    """Each load registers a property observer and must take it back.

    Over one play a leak is invisible: the wait works, the file plays, and
    the only trace is one extra handler. It is a queue -- twelve episodes,
    an album, a slideshow -- that turns that into every duration change
    being delivered to a growing list of dead closures. This is also the
    only assertion that ``unbind_property_observer`` / ``unobserve_property``
    is reached with something that actually matches what was registered:
    an id that does not resolve, or a handler compared by identity against
    a copy, both unregister nothing and raise nothing.
    """

    def test_repeated_starts_do_not_accumulate_property_observers(self):
        pm = build(test=self)
        counts = []
        for index in range(4):
            answer_duration(self, pm)
            with mock.patch.object(player_module.settings,
                                   "playback_timeout", 1):
                pm._play_media(make_video(item_id="v%d" % index),
                               "http://example.invalid/%d.mkv" % index)
            counts.append(len(pm._player._property_observers.get("duration",
                                                                 [])))

        self.assertEqual(counts, [0, 0, 0, 0],
                         "the load wait left its observer behind: %r" % counts)


class ObserverDispatchTest(unittest.TestCase):
    """Which registration API the shim reaches for, and the trap in the
    other one.

    ``mpv_events`` picks by asking the *class* whether it has
    ``bind_property_observer``. A fake carrying both surfaces answers yes on
    both matrix legs, which is what this suite did until the fake was split
    -- the leg named "libmpv" was exercising jsonipc's branch and the libmpv
    branch was dead code in every run.
    """

    def test_this_leg_has_exactly_one_of_the_two_surfaces(self):
        player = h.fake_mpv_class()()
        ext = hasattr(type(player), "bind_property_observer")
        self.assertEqual(ext, h.BACKEND == "jsonipc",
                         "the fake's surface does not match the backend this "
                         "leg is named after, so the dispatch under test is "
                         "not the one that runs in production")
        self.assertNotEqual(
            ext, hasattr(type(player), "observe_property"),
            "the fake has both backends' observer APIs; whichever branch "
            "loses is untested on every leg")

    def test_a_bound_method_survives_registration_and_removal(self):
        """The reason ``mpv_events.observe`` exists at all.

        python-mpv's ``property_observer`` decorator writes an attribute onto
        the callback it is handed, and a bound method has no ``__dict__`` to
        take it. Everything the player registers is a bound method, so a
        change back to the decorator breaks one backend at runtime and
        nothing else.
        """
        player = h.fake_mpv_class()()
        seen = []

        class Listener:
            def on_change(self, name, value):
                seen.append((name, value))

        listener = Listener()
        token = mpv_events.observe(player, "duration", listener.on_change)
        player.fire_property("duration", 42.0)
        mpv_events.unobserve(player, "duration", listener.on_change, token)
        player.fire_property("duration", 43.0)

        self.assertEqual(seen, [("duration", 42.0)])

    @unittest.skipUnless(h.BACKEND == "libmpv",
                         "the decorator trap is python-mpv's")
    def test_python_mpvs_decorator_still_rejects_a_bound_method(self):
        """The guard on the guard.

        If the fake ever accepts a bound method here, the test above stops
        meaning anything -- it would pass just as well against the decorator
        this codebase went out of its way to stop using.
        """
        player = h.fake_mpv_class()()

        class Listener:
            def on_change(self, name, value):
                pass

        with self.assertRaises(AttributeError):
            player.property_observer("duration")(Listener().on_change)


class WindowGeometryTest(unittest.TestCase):
    """``_sync_window_geometry`` re-arms mpv's geometry option at the window's
    *current* size before each load, so X11's re-apply on reconfig is a no-op
    instead of a resize command.

    Every read it makes (``fullscreen``, ``window_maximized``, ``osd_width``,
    ``osd_height``) was absent from the fake, and the whole body is wrapped in
    one ``except Exception: return`` -- so this method has never done anything
    in this suite. It returned at the first read, every time, and looked fine.
    """

    def setUp(self):
        self.pm = build(test=self)
        self.player = self.pm._player

    def test_the_geometry_is_rearmed_at_the_live_window_size(self):
        self.player.osd_width, self.player.osd_height = 1600, 900
        self.pm._sync_window_geometry()
        self.assertEqual(self.player.geometry, "1600x900")

    def test_a_fullscreen_window_is_left_alone(self):
        """...and fullscreen is asked about the way the shim sets it.

        ``set_fullscreen`` writes ``fs``; this method reads ``fullscreen``.
        They are one property under two names on a real mpv, so a fake with
        two independent attributes would have the window agreeing it is not
        fullscreen immediately after being made fullscreen -- and this test
        would pass while asserting the opposite of its name.
        """
        self.player.osd_width, self.player.osd_height = 1600, 900
        self.pm.set_fullscreen(True)
        self.pm._sync_window_geometry()
        self.assertIsNone(self.player.geometry,
                          "a resize was commanded on a fullscreen window")

    def test_a_maximized_window_is_left_alone(self):
        self.player.osd_width, self.player.osd_height = 1600, 900
        self.player.window_maximized = True
        self.pm._sync_window_geometry()
        self.assertIsNone(self.player.geometry,
                          "re-arming a maximized window un-maximizes it")

    def test_an_unmapped_window_keeps_the_last_armed_size(self):
        """A window being built or torn down reports nonsense. Arming that is
        worse than arming nothing: the value is what mpv resizes to next."""
        self.player.osd_width, self.player.osd_height = 1600, 900
        self.pm._sync_window_geometry()
        self.player.osd_width, self.player.osd_height = 0, 0
        self.pm._sync_window_geometry()
        self.assertEqual(self.player.geometry, "1600x900")

    def test_the_armed_size_follows_the_window_over_several_resizes(self):
        """The value is cached (``_geometry_armed``) to skip redundant writes,
        and a cache compared against the wrong thing pins the first answer
        forever -- which one resize cannot show."""
        seen = []
        for size in ((1600, 900), (1280, 720), (1920, 1080)):
            self.player.osd_width, self.player.osd_height = size
            self.pm._sync_window_geometry()
            seen.append(self.player.geometry)
        self.assertEqual(seen, ["1600x900", "1280x720", "1920x1080"])


class PlaystateSnapshotTest(unittest.TestCase):
    """What the now-playing bar is handed on each state change.

    ``chapter_list`` and ``demuxer_cache_state`` were both absent from the
    fake and both are read inside their own ``except Exception``, so the
    snapshot has only ever been built with no chapters and no buffered
    ranges. Chapters are what make an audiobook navigable -- a single .m4b
    is one item whose chapters live in the file, so mpv is the only thing
    that knows them.
    """

    def setUp(self):
        self.pm = build(test=self)
        self.player = self.pm._player
        self.states = []
        self.pm.on_playstate = self.states.append
        self.pm._video = make_video()
        self.player.playback_abort = False

    def test_the_files_chapters_reach_the_bar(self):
        self.player.chapter_list = [
            {"title": "Chapter One", "time": 0.0},
            {"title": "Chapter Two", "time": 930.5},
        ]
        self.pm.push_playstate()
        h.drain_playstates(self.pm)
        self.assertEqual(self.states[-1]["chapters"],
                         [{"title": "Chapter One", "time": 0.0},
                          {"title": "Chapter Two", "time": 930.5}])

    def test_a_chapter_without_a_title_still_gets_a_tick(self):
        """mpv reports untitled chapters with no ``title`` key at all. The
        bar draws a tick per chapter, so dropping one loses the position,
        not just the label."""
        self.player.chapter_list = [{"time": 0.0}, {"time": 60.0}]
        self.pm.push_playstate()
        h.drain_playstates(self.pm)
        self.assertEqual([c["time"] for c in self.states[-1]["chapters"]],
                         [0.0, 60.0])
        self.assertEqual([c["title"] for c in self.states[-1]["chapters"]],
                         ["", ""])

    def test_the_buffered_ranges_reach_the_bar(self):
        self.player.demuxer_cache_state = {
            "seekable-ranges": [{"start": 0.0, "end": 120.25}]}
        self.pm.push_playstate()
        h.drain_playstates(self.pm)
        self.assertEqual(self.states[-1]["ranges"], [[0.0, 120.25]])

    def test_the_snapshot_follows_the_file_over_several_items(self):
        """Chapters ride the snapshot instead of being read per frame, which
        is a cache by another name: the risk is the previous item's chapters
        outliving it, and one push cannot show that."""
        seen = []
        for index, chapters in enumerate(([{"title": "A", "time": 0.0}],
                                          [],
                                          [{"title": "C", "time": 5.0}])):
            self.pm._video = make_video(item_id="v%d" % index)
            self.player.chapter_list = chapters
            self.pm.push_playstate()
            h.drain_playstates(self.pm)
            seen.append([c["title"] for c in self.states[-1]["chapters"]])
        self.assertEqual(seen, [["A"], [], ["C"]])


class FullscreenIntentTest(unittest.TestCase):
    """`fullscreen_disable` is the *user's* "I left fullscreen" and is read at
    the next playback start. Only a toggle the user made may write it.

    `set_fullscreen(False)` from the update notice (`UpdateChecker.open`) is
    the app leaving fullscreen for its own reasons -- so the browser can show
    the release page -- and used to record it as the user's intent: the next
    film then played windowed with `fullscreen` on. The persisted-setting
    test in test_mpv_lifecycle could not see this; it checks the setting,
    not the flag."""

    def _start_after(self, leave_fullscreen):
        def prepare(pm):
            pm._player.fs = True
            leave_fullscreen(pm)
            self.assertFalse(pm._player.fs, "the setup did not leave fullscreen")
        return start_media(self, prepare=prepare, fullscreen=True)

    def test_the_update_notice_does_not_cancel_auto_fullscreen(self):
        from jellyfin_mpv_shim.update_check import UpdateChecker

        def update_notice(pm):
            with mock.patch("webbrowser.open"):
                UpdateChecker(pm).open()

        pm = self._start_after(update_notice)
        self.assertTrue(pm._player.fs,
                        "the next film started windowed after the update "
                        "notice left fullscreen")

    def test_a_user_leaving_fullscreen_still_keeps_the_next_film_windowed(self):
        """The other half, so the fix cannot be "never record it"."""
        def user_toggle(pm):
            with mock.patch.object(player_module.settings, "save"):
                pm.toggle_fullscreen()

        pm = self._start_after(user_toggle)
        self.assertFalse(pm._player.fs,
                         "a user's own exit from fullscreen was forgotten "
                         "by the next start")


class AudioLayoutChangeTest(unittest.TestCase):
    """#865: the downmix is per layout, so a track switch that keeps the
    codec but changes the layout (a 5.1 AC3 track to a 7.1 one) re-decides
    it; observing the codec alone left the 5.1 pan on the 7.1 track."""

    def test_a_same_codec_layout_switch_re_decides_the_downmix(self):
        from jellyfin_mpv_shim.player_audio import downmix_filter
        pm = h.build_player(player_module, test=self)
        pm._mpv_alive = False
        pm._ensure_mpv()
        layout = {"now": "5.1"}
        real = pm._mpv_property

        def prop(name):
            if name == "current-tracks/audio":
                return {"id": 1}
            if name == "current-tracks/audio/demux-channels":
                return layout["now"]
            return real(name)

        pm._mpv_property = prop

        def drain():
            while not pm.evt_queue.empty():
                func, args = pm.evt_queue.get_nowait()
                func(*args)

        with mock.patch.object(player_module.settings, "audio_mode",
                               "stereo"), \
                mock.patch.object(player_module.settings, "audio_downmix",
                                  "rfc7845"):
            drain()
            pm._player.fire_property("current-tracks/audio/codec", "ac3")
            drain()
            self.assertTrue(any(
                downmix_filter("rfc7845", "5.1") in " ".join(map(str, c))
                for c in pm._player.commands), "the 5.1 pan never applied")
            layout["now"] = "7.1"
            pm._player.fire_property("current-tracks/audio/demux-channels",
                                     "7.1")
            drain()
        want = downmix_filter("rfc7845", "7.1")
        self.assertTrue(
            any(want in " ".join(map(str, c)) for c in pm._player.commands),
            "the 7.1 pan was never applied")



class ResumeRidesOnTheLoadTest(unittest.TestCase):
    """#882: the resume is mpv's per-file `start`, handed over with the file.

    A `set playback-time` once `duration` was in was refused while a slow
    external subtitle held playback off (measured: a 1.5 s sidecar, both
    backends), and the film played from 0. Several starts on one player,
    because a per-file option that outlived its item would be the next
    item's bug.
    """

    def _start(self, pm, n, offset):
        pm._start_in_progress = True          # what play() sets
        answer_duration(self, pm, 100.0 + n)
        url = "http://example.invalid/%d.mkv" % n
        mark = len(pm._player.commands)
        with mock.patch.object(player_module.settings, "playback_timeout", 2):
            pm._play_media(make_video(item_id="v%d" % n), url,
                           offset=offset, is_initial_play=True)
        return url, pm._player.commands[mark:]

    def test_the_position_goes_in_with_the_load_and_stays_with_its_item(self):
        pm = build(test=self)
        for n, offset in enumerate((1234.5, 0, 60.0, 0, 7.25)):
            url, sent = self._start(pm, n, offset)
            loads = [c for c in sent if c[:1] == ("loadfile",)]
            self.assertEqual(
                [], [c for c in sent if c[:2] == ("set", "playback-time")],
                "start %d seeked after the load" % n)
            self.assertEqual(url, pm._player.played[-1])
            if offset:
                self.assertEqual(
                    [("loadfile", url, "replace", -1, "start=%.3f" % offset)],
                    loads, "start %d" % n)
                self.assertEqual(offset, pm._player.playback_time)
                self.assertEqual(offset, pm.last_seek)
            else:
                self.assertEqual([], loads,
                                 "start %d carried options it had no "
                                 "reason to" % n)

    def test_an_mpv_before_0_38_gets_the_form_it_takes(self):
        """The index came in 0.38, ahead of the options; the version is read
        once, when mpv is set up."""
        pm = build(test=self)
        pm._player.mpv_version = "mpv 0.37.0"
        pm._loadfile_takes_index = player_module.loadfile_takes_index(
            pm._player.mpv_version)
        url, sent = self._start(pm, 0, 90.0)
        self.assertEqual([("loadfile", url, "replace", "start=90.000")],
                         [c for c in sent if c[:1] == ("loadfile",)])
        self.assertEqual(90.0, pm._player.playback_time)

    def test_the_version_is_read_from_the_mpv_it_runs(self):
        pm = build(test=self)
        self.assertEqual(
            player_module.loadfile_takes_index(pm._player.mpv_version),
            pm._loadfile_takes_index)

    def test_a_misread_version_still_resumes(self):
        """The form is refused before anything loads, so the other one is
        tried. Played from 0 instead, the first timeline tick would report 0
        over the saved position."""
        pm = build(test=self)
        pm._player.mpv_version = "mpv 0.37.0"        # mpv refuses the index
        pm._loadfile_takes_index = True               # what the shim believes
        url, sent = self._start(pm, 0, 90.0)
        self.assertEqual(("loadfile", url, "replace", "start=90.000"),
                         [c for c in sent if c[:1] == ("loadfile",)][-1])
        self.assertEqual(90.0, pm._player.playback_time)
        self.assertEqual(90.0, pm.last_seek)

    def test_a_load_mpv_refuses_outright_still_plays_the_file(self):
        pm = build(test=self)
        real = pm._player.command

        def refuse_loadfile(*args):
            if args[:1] == ("loadfile",):
                raise ValueError("Invalid value for mpv parameter", -4)
            return real(*args)

        pm._player.command = refuse_loadfile
        with self.assertLogs(player_module.log, "WARNING"):
            url, _sent = self._start(pm, 0, 90.0)
        self.assertEqual(url, pm._player.played[-1])
        self.assertIsNotNone(pm._video, "the start did not finish")

    def test_a_late_seek_end_does_not_skip_a_resumed_intro(self):
        """`do_not_handle_pause` drops `seeking` for the whole start, and a
        slow sidecar can put the start seek's end after the start has
        finished. Its beginning was dropped, so the comparison is against
        whatever the last item left behind -- lower than a resume into an
        intro, which reads as a forward seek and skips it."""
        pm = build(test=self)
        skips = []
        pm.skip_intro = lambda: skips.append(1)
        pm.playback_time_before_seek = 10.0          # the previous item's
        self._start(pm, 0, 30.0)
        pm.is_in_intro = True
        pm._last_ui_seek_time = 0.0                  # a load slower than 2 s
        pm._player.playback_time = 30.0
        with mock.patch.object(player_module.settings,
                               "skip_intro_on_seek", True):
            pm._on_seeking("seeking", False)
        self.assertEqual([], skips,
                         "a resume into the intro skipped it with no input")

class _JournalClient:
    """A client whose reports go into the player's journal, so their order
    against mpv and against the next item's PlaybackInfo is one sequence."""

    def __init__(self, journal):
        self.jellyfin = self
        self.stops = []
        self.journal = journal
        self.config = mock.Mock(data={})
        self.http = mock.Mock()
        self.http._get_authenication_header.side_effect = RuntimeError

    def session_stop(self, options):
        self.stops.append(options)
        self.journal.record("server", "stop", options.get("ItemId"))

    def session_playing(self, options):
        self.journal.record("server", "playing", options.get("ItemId"))

    def session_progress(self, options):
        pass


def _live_video(journal, client, item_id, live=True, has_next=False):
    """A video `play()` can run start to finish. A live source holds a tuner
    until its stream is closed (`Video.terminate_transcode`)."""
    from tests.integration.test_player_state_machine import FakeVideo

    video = FakeVideo(item_id=item_id, client=client, has_next=has_next)
    video.item = {"MediaType": "Video", "Id": item_id}
    video.get_proper_title = lambda: item_id
    video.get_current_streams = lambda: (None, None)
    video.resolve_tracks_for_negotiation = lambda: None
    video.foreign_subtitle_hosts = lambda: set()
    video.reauthorize_sidecars = lambda: None
    if live:
        video.media_source = {"Id": "ms-" + item_id,
                              "LiveStreamId": "live-" + item_id}

    def get_playback_url():
        journal.record("server", "playbackinfo", item_id)
        return "http://example.invalid/%s.ts" % item_id

    def terminate_transcode():
        video.terminated = True
        journal.record("server", "close", item_id)

    video.get_playback_url = get_playback_url
    video.terminate_transcode = terminate_transcode
    return video


class AReplacedItemIsEndedTest(unittest.TestCase):
    """#887: an item played over another used to send no stop for it and
    never close its stream, so Live TV held its tuner until the server
    restarted. The outgoing item is ended at the top of `play()`: its stream
    closed before the next item's PlaybackInfo (on a one-tuner box the close
    has to win), its stop reported before the next item's first playing
    report. Not through `stop()`, which would leave a SyncPlay group and send
    the browser to the library between the two."""

    def setUp(self):
        self.pm = pm = h.build_player(player_module, test=self)
        pm.action_trigger = threading.Event()
        pm.timeline_trigger = threading.Event()
        self.client = _JournalClient(pm.journal)
        self.stopped_pushes = []
        real_push = pm.push_playstate

        def push(*a, **k):
            if k.get("stopped"):
                self.stopped_pushes.append(1)
                pm.journal.mark("pushed-stopped")
            return real_push(*a, **k)
        pm.push_playstate = push
        for key, value in (("playback_timeout", 2),
                           ("thumbnail_enable", False),
                           ("fullscreen", False)):
            patch = mock.patch.object(player_module.settings, key, value)
            patch.start()
            self.addCleanup(patch.stop)

    def video(self, item_id, live=True):
        return _live_video(self.pm.journal, self.client, item_id, live)

    def start(self, video, succeed=True):
        if succeed:
            # A new value each time: the load wait drops a repeat of the
            # previous file's as stale (docs/mpv-backends.md section 9).
            self.durations = getattr(self, "durations", 99.0) + 1
            answer_duration(self, self.pm, self.durations)
        self.pm.play(video, apply_memory=False)
        self.assertTrue(self.pm._reporter.drain(5))

    def test_each_replaced_item_is_stopped_and_closed_first(self):
        items = [self.video(i) for i in "ABCD"]
        for video in items:
            self.start(video)
            self.assertIs(self.pm._video, video)
        journal = self.pm.journal
        for out, new in zip(items, items[1:]):
            journal.order("server.close:" + out.item_id,
                                 "server.playbackinfo:" + new.item_id)
            journal.order("server.stop:" + out.item_id,
                                 "server.playing:" + new.item_id)
        for video in items[:-1]:
            self.assertEqual(1, journal.count("server.stop:" + video.item_id),
                             video.item_id)
            self.assertEqual(1, journal.count("server.close:" + video.item_id),
                             video.item_id)
        self.assertEqual([], self.stopped_pushes,
                         "the browser was sent to the library between items")

    def test_a_replacement_that_fails_reports_the_outgoing_once(self):
        a, b = self.video("A"), self.video("B")
        self.start(a)
        self.start(b, succeed=False)            # times out
        self.assertIsNone(self.pm._video)
        journal = self.pm.journal
        self.assertEqual(1, journal.count("server.stop:A"))
        self.assertEqual(1, journal.count("server.close:A"))
        self.assertEqual(1, len(self.stopped_pushes),
                         "a failed start has to bring the browser back")
        self.assertEqual(0, journal.count("server.stop:B"))

    def test_an_advance_reports_the_finished_item_once(self):
        a, b = self.video("A", live=False), self.video("B", live=False)
        self.start(a)
        self.pm.send_timeline_stopped(True)     # what the advance does first
        self.start(b)
        self.assertTrue(self.pm._reporter.drain(5))
        self.assertEqual(1, self.pm.journal.count("server.stop:A"))

    def test_playing_the_same_video_again_is_not_a_replacement(self):
        """`restart_playback` replays the video it holds."""
        a = self.video("A")
        self.start(a)
        self.start(a)
        self.assertEqual(0, self.pm.journal.count("server.stop:A"))
        self.assertEqual(0, self.pm.journal.count("server.close:A"))


class AStopDuringAStartTest(unittest.TestCase):
    """The phone's Stop while a film opens used to wait for the start to
    finish -- `stop()` takes the lock a start holds -- and then stop nothing,
    because the film was not yet the video. Every stop entry cancels a start
    in flight first (`request_stop`)."""

    def test_a_remote_stop_abandons_the_start(self):
        from jellyfin_mpv_shim import event_handler
        pm = build(test=self)
        client = _JournalClient(pm.journal)
        for name, value in (("playerManager", pm),
                            ("timelineManager", mock.Mock())):
            patch = mock.patch.object(event_handler, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        for n in range(3):
            video = _live_video(pm.journal, client, "film%d" % n, live=False)
            with mock.patch.object(player_module.settings,
                                   "playback_timeout", 30):
                start = threading.Thread(target=pm.play, args=(video,), kwargs={"apply_memory": False},
                                         daemon=True)
                start.start()
                deadline = time.monotonic() + 5
                while not pm._loading:
                    self.assertLess(time.monotonic(), deadline,
                                    "the start never reached its load wait")
                    time.sleep(0.005)
                stop = threading.Thread(
                    target=event_handler.eventHandler.play_state,
                    args=(client, "Playstate", {"Command": "Stop"}),
                    daemon=True)
                stop.start()
                stop.join(2)
                self.assertFalse(stop.is_alive(),
                                 "Stop waited for the start to finish")
                start.join(2)
                self.assertFalse(start.is_alive(), "the start went on")
            self.assertIsNone(pm._video)
            self.assertTrue(pm._reporter.drain(5))
            pm.journal.never("server.playing:" + video.item_id)



class AStartThatWillNotPlayEndsWhatItLeavesTest(unittest.TestCase):
    """Owner, 2026-12-20: "Server should get the stop, otherwise it can leave
    stranded player UI in jellyfin-web." Every way a start ends without
    playing -- a Stop, a timeout -- ends what it leaves: the item the server
    holds as playing gets its stop, at a real position; the stream the start
    negotiated is released (one tuner: a cancelled channel held it, #887);
    the browser hears of the cancel before the stopped playstate it would
    otherwise hold its loading screen against."""

    def setUp(self):
        self.pm = pm = h.build_player(player_module, test=self)
        pm.action_trigger = threading.Event()
        pm.timeline_trigger = threading.Event()
        self.client = _JournalClient(pm.journal)
        real_push = pm.push_playstate

        def push(*a, **k):
            if k.get("stopped"):
                pm.journal.mark("pushed-stopped")
            return real_push(*a, **k)
        pm.push_playstate = push
        pm.on_start_ended = (
            lambda info: pm.journal.record("ui", "ended", info["outcome"]))
        for key, value in (("playback_timeout", 30),
                           ("thumbnail_enable", False),
                           ("fullscreen", False)):
            patch = mock.patch.object(player_module.settings, key, value)
            patch.start()
            self.addCleanup(patch.stop)

    def video(self, item_id, live=True, has_next=False):
        return _live_video(self.pm.journal, self.client, item_id, live,
                           has_next)

    def play(self, video, offset=0):
        """A start that succeeds."""
        self.durations = getattr(self, "durations", 99.0) + 1
        answer_duration(self, self.pm, self.durations)
        self.pm.play(video, offset, apply_memory=False)
        self.assertIs(self.pm._video, video)

    def stop_while_loading(self, video, offset=0):
        """Start ``video`` and press Stop while mpv is loading it."""
        start = threading.Thread(
            target=self.pm.play, args=(video, offset),
            kwargs={"apply_memory": False}, daemon=True)
        start.start()
        deadline = time.monotonic() + 5
        while not self.pm._loading:
            self.assertLess(time.monotonic(), deadline,
                            "the start never reached its load wait")
            time.sleep(0.005)
        self.assertTrue(self.pm.request_stop(), "no start was in flight")
        start.join(5)
        self.assertFalse(start.is_alive(), "the start went on")
        self.assertTrue(self.pm._reporter.drain(5))

    def assert_ended_at(self, video, seconds):
        journal = self.pm.journal
        self.assertIsNone(self.pm._video, "the player still holds a film")
        self.assertEqual(1, journal.count("server.stop:" + video.item_id))
        stop = [s for s in self.client.stops
                if s.get("ItemId") == video.item_id][-1]
        self.assertEqual(int(seconds * 10000000), stop["PositionTicks"])

    def test_a_stop_during_a_track_change_ends_the_film_where_it_was(self):
        """`restart_playback` replays the video it holds, at the position
        it read; Stop ends it there, three times running. An episode with
        a next one: a lone film was tidied by the end-of-file handler."""
        for n in range(3):
            self.pm.journal.reset()
            film = self.video("film%d" % n, has_next=True)
            self.play(film)
            self.stop_while_loading(film, offset=42.0 + n)
            self.assert_ended_at(film, 42.0 + n)
            self.assertGreaterEqual(
                self.pm.journal.count("server.close:" + film.item_id), 1)
            self.pm.journal.order("ui.ended:cancelled",
                                  "test:pushed-stopped")

    def test_a_track_change_that_times_out_ends_the_film_too(self):
        film = self.video("film", has_next=True)
        self.play(film)
        with mock.patch.object(player_module.settings, "playback_timeout", 1):
            self.pm.play(film, 42.0, apply_memory=False)    # never loads
        self.assertTrue(self.pm._reporter.drain(5))
        self.assert_ended_at(film, 42.0)

    def test_a_cancelled_channel_lets_its_own_tuner_go(self):
        for n in range(3):
            first, second = self.video("a%d" % n), self.video("b%d" % n)
            self.play(first)
            self.stop_while_loading(second)
            journal = self.pm.journal
            self.assertIsNone(self.pm._video)
            self.assertEqual(1, journal.count("server.stop:" + first.item_id))
            self.assertEqual(
                1, journal.count("server.close:" + second.item_id),
                "the cancelled channel kept its tuner")
            journal.never("server.playing:" + second.item_id)

    def test_a_stop_during_stream_setup_still_stops_the_film(self):
        """After the last cancel check and before the start lets go of
        `_start_in_progress`, `request_stop` can only cancel. The start
        has to honour it: the film was announced playing, so it ends with
        a stop at its start position."""
        for where in ("configure_streams", "set_paused"):
            film = self.video("film-" + where, live=False)
            real = getattr(self.pm, where)
            fired = []

            def stop_here(*a, _real=real, **k):
                if not fired:
                    fired.append(1)
                    self.assertTrue(self.pm.request_stop())
                return _real(*a, **k)
            with mock.patch.object(self.pm, where, stop_here):
                self.durations = getattr(self, "durations", 99.0) + 1
                answer_duration(self, self.pm, self.durations)
                self.pm.play(film, 30.0, apply_memory=False)
            self.assertTrue(self.pm._reporter.drain(5))
            self.assertEqual([1], fired, where)
            self.assert_ended_at(film, 30.0)

    def pushed_stopped(self):
        return self.pm.journal.count("test:pushed-stopped")

    def test_a_stop_during_a_first_start_returns_to_the_library(self):
        """Nothing playing before: the browser has no film to wait on and
        returns on the stopped playstate, which nothing else sends. Owner,
        2026-12-20: a Stop at any point quits the player and goes back to
        the library. Three rounds, one stopped push each."""
        for n in range(3):
            before = self.pushed_stopped()
            film = self.video("first%d" % n)
            self.stop_while_loading(film)
            self.assertIsNone(self.pm._video)
            self.assertEqual(before + 1, self.pushed_stopped(),
                             "the library was never told the start is over")
            journal = self.pm.journal
            self.assertEqual(1, journal.count("server.close:" + film.item_id))
            journal.never("server.stop:" + film.item_id)
            journal.order("ui.ended:cancelled", "test:pushed-stopped")

    def test_a_stop_before_mpv_has_the_file_returns_too(self):
        """The same at the two checkpoints before the load: during
        PlaybackInfo and during the profile lookup."""
        for where in ("get_playback_url", "_warm_shader_scope"):
            before = self.pushed_stopped()
            film = self.video("early-" + where)
            target = film if where == "get_playback_url" else self.pm
            real = getattr(target, where)

            def stop_here(*a, _real=real, **k):
                self.assertTrue(self.pm.request_stop())
                return _real(*a, **k)
            with mock.patch.object(target, where, stop_here):
                self.pm.play(film, apply_memory=False)
            self.assertTrue(self.pm._reporter.drain(5))
            self.assertIsNone(self.pm._video, where)
            self.assertEqual(before + 1, self.pushed_stopped(), where)
            self.pm.journal.never("server.playing:" + film.item_id)

    def test_a_start_that_cannot_play_says_so_and_returns(self):
        """No url (a virtual episode), and a PlaybackInfo that raised: the
        browser hears which, then the stopped push. Only the failure can be
        retried."""
        for kind in ("unplayable", "failed"):
            before = self.pushed_stopped()
            film = self.video("bad-" + kind)

            def answer(_kind=kind):
                if _kind == "failed":
                    raise RuntimeError("PlaybackInfo refused")
                return None
            film.get_playback_url = answer
            if kind == "failed":
                with self.assertRaises(RuntimeError):
                    self.pm.play(film, apply_memory=False)
            else:
                self.pm.play(film, apply_memory=False)
            self.assertTrue(self.pm._reporter.drain(5))
            self.assertEqual(before + 1, self.pushed_stopped(), kind)
            self.pm.journal.order("ui.ended:" + kind, "test:pushed-stopped")
            self.assertEqual(kind == "failed",
                             self.pm._failed_playback is not None, kind)

    def test_a_stop_taken_as_the_start_finishes_is_never_lost(self):
        """F2: Stop read the start as in flight, the start finished, then
        Stop published its cancel, returned True, and nothing stopped the
        film. Held right there: the cancel's log line."""
        film = self.video("race", live=False)
        released = threading.Event()
        real_info = player_module.log.info

        def held(msg, *a, **k):
            if msg == "Cancelling playback start.":
                released.wait(5)
            return real_info(msg, *a, **k)

        stopper = []

        def stop_from_the_phone(*a, _real=self.pm.set_paused, **k):
            if not stopper:
                t = threading.Thread(
                    target=lambda: stopper.append(self.pm.request_stop()),
                    daemon=True)
                stopper.append(t)
                t.start()
                time.sleep(0.05)
            return _real(*a, **k)
        with mock.patch.object(player_module.log, "info", held), \
                mock.patch.object(self.pm, "set_paused", stop_from_the_phone):
            self.durations = getattr(self, "durations", 99.0) + 1
            answer_duration(self, self.pm, self.durations)
            starter = threading.Thread(
                target=self.pm.play, args=(film, 0),
                kwargs={"apply_memory": False}, daemon=True)
            starter.start()
            starter.join(3)
            released.set()
            starter.join(5)
            stopper[0].join(5)
        self.assertTrue(self.pm._reporter.drain(5))
        self.assertIsNone(self.pm._video,
                          "the film played on after the Stop")

    def test_a_failure_after_the_start_has_played_leaves_the_film(self):
        """Once committed it is playing: a later step that raises is that
        step's failure, not the start's."""
        film = self.video("committed", live=False)
        with mock.patch.object(self.pm.update_check, "check",
                               side_effect=RuntimeError("after")):
            self.durations = getattr(self, "durations", 99.0) + 1
            answer_duration(self, self.pm, self.durations)
            with self.assertRaises(RuntimeError):
                self.pm.play(film, apply_memory=False)
        self.assertTrue(self.pm._reporter.drain(5))
        self.assertIs(self.pm._video, film, "a playing film was ended")
        self.pm.journal.never("server.stop:" + film.item_id)

    def test_a_restart_with_no_readable_position_keeps_the_last_one(self):
        """C17: mpv cannot say where it is mid-reload; the stop carries the
        last known position, not 0."""
        film = self.video("unread", has_next=True)
        self.play(film)
        self.pm._last_playback_position = 42.0
        self.stop_while_loading(film, offset=None)
        self.assert_ended_at(film, 42.0)

    def test_a_restart_whose_renegotiation_has_no_source(self):
        """C5: the failed answer has already replaced the ids; the stop is
        the one captured before it, at the restart's position."""
        film = self.video("nosource", has_next=True)
        self.play(film)

        def no_source():
            film.media_source = None
            return None
        film.get_playback_url = no_source
        self.pm.play(film, 42.0, apply_memory=False)
        self.assertTrue(self.pm._reporter.drain(5))
        self.assert_ended_at(film, 42.0)

    def test_a_lone_film_stopped_during_a_track_change(self):
        """No next item, so mpv's `playback-abort` queues the finish: that
        must not report the film finished, before or after the stop. The
        fake does not fire it (`_go_idle`), so both orders by hand."""
        for order in ("before-stop", "after-stop"):
            self.pm.journal.reset()
            self.client.stops.clear()
            film = self.video("lone-" + order, has_next=False)
            self.play(film)
            real_abort = self.pm._abort_load

            def abort_then_fire(_real=real_abort, _order=order):
                _real()
                if _order == "before-stop":
                    self.pm._player.fire_property("playback-abort", True)
            with mock.patch.object(self.pm, "_abort_load", abort_then_fire):
                self.stop_while_loading(film, offset=42.0)
            if order == "after-stop":
                self.pm._player.fire_property("playback-abort", True)
            while not self.pm.evt_queue.empty():
                func, args = self.pm.evt_queue.get_nowait()
                func(*args)
            self.assertTrue(self.pm._reporter.drain(5))
            self.assert_ended_at(film, 42.0)
            self.assertEqual(1, len(self.client.stops), order)

    def test_the_stop_and_the_commit_take_turns(self):
        """F2 at the decision itself: Stop has read the start as in flight
        and is about to mark it cancelled when the start tries to commit.
        One section of `_START_LOCK` makes the commit wait and then end the
        film; read and write as two steps let it play and the Stop vanish."""
        film = self.video("turns", live=False)
        stopper = []

        class Paused(player_module._Start):
            """Holds the Stop between its read and its write, for as long
            as the start could take to commit."""

            @property
            def cancelled(self):
                return self.__dict__.get("_c", False)

            @cancelled.setter
            def cancelled(self, value):
                if value and stopper and \
                        threading.current_thread() is stopper[0]:
                    deadline = time.monotonic() + 1
                    while (self.outcome != "played"
                           and time.monotonic() < deadline):
                        time.sleep(0.005)
                self.__dict__["_c"] = value

        def stop_from_the_phone(*a, _real=self.pm.set_paused, **k):
            if not stopper:
                t = threading.Thread(target=self.pm.request_stop,
                                     daemon=True)
                stopper.append(t)
                t.start()
                time.sleep(0.05)
            return _real(*a, **k)
        with mock.patch.object(player_module, "_Start", Paused), \
                mock.patch.object(self.pm, "set_paused", stop_from_the_phone):
            self.durations = getattr(self, "durations", 99.0) + 1
            answer_duration(self, self.pm, self.durations)
            self.pm.play(film, 0, apply_memory=False)
            stopper[0].join(5)
        self.assertTrue(self.pm._reporter.drain(5))
        self.assertIsNone(self.pm._video, "the film played on after the Stop")

    def test_the_loading_screens_cancel_as_the_start_plays(self):
        """C1: the start has just committed and still holds the lock; the
        loading screen's Cancel finds nothing to cancel, so it is a Stop,
        and the screen enters the library at once, ending the HUD session.
        The Stop must survive that."""
        from jellyfin_mpv_shim.mpvtk_browser.gateway import PlayerGateway

        for n in range(3):
            film = self.video("cancelled-late%d" % n, live=False)
            self.play(film)
            held, go = threading.Event(), threading.Event()

            def finishing():
                with self.pm._lock:     # the tail of a committed start
                    held.set()
                    go.wait(5)
            t = threading.Thread(target=finishing, daemon=True)
            t.start()
            self.assertTrue(held.wait(5))
            with mock.patch.object(player_module, "playerManager", self.pm):
                self.assertFalse(PlayerGateway().cancel_load())
            self.pm.end_hud_session()   # what entering the library does
            go.set()
            t.join(5)
            while not self.pm.evt_queue.empty():
                func, args = self.pm.evt_queue.get_nowait()
                func(*args)
            self.assertTrue(self.pm._reporter.drain(5))
            self.assertIsNone(self.pm._video,
                              "the film played on under the library")

    def test_a_click_that_starts_nothing_ends_its_spinner(self):
        """A click whose item cannot start (no client and no local copy)
        makes no start, so the gateway has the player say so: the browser
        hears it, and a stopped push returns the window."""
        from jellyfin_mpv_shim.mpvtk_browser.gateway import PlayerGateway
        from jellyfin_mpv_shim.mpvtk_browser.gateway import deps

        for n in range(3):
            before = self.pushed_stopped()
            with mock.patch.object(player_module, "playerManager", self.pm), \
                    mock.patch.object(deps, "clientManager",
                                      mock.Mock(clients={})):
                PlayerGateway().play_list(["missing%d" % n], "gone", 0)
            self.assertEqual(before + 1, self.pushed_stopped(), n)
            self.pm.journal.order("ui.ended:unplayable",
                                  "test:pushed-stopped")

    def test_a_resumed_start_stopped_before_it_plays_keeps_its_place(self):
        """C3: held at its resume point, mpv may have no position yet; the
        stop carries the resume point, not 0."""
        film = self.video("resumed", live=False)
        fired = []

        def stop_here(*a, _real=self.pm.set_paused, **k):
            if not fired:
                fired.append(1)
                self.pm._player.playback_time = None
                self.assertTrue(self.pm.request_stop())
            return _real(*a, **k)
        with mock.patch.object(self.pm, "set_paused", stop_here):
            self.durations = getattr(self, "durations", 99.0) + 1
            answer_duration(self, self.pm, self.durations)
            self.pm.play(film, 1800.0, apply_memory=False)
        self.assertTrue(self.pm._reporter.drain(5))
        self.assert_ended_at(film, 1800.0)

    def test_a_start_that_lost_the_window_touches_nothing(self):
        """C4: A is replaced by B, which plays before A gets the lock. A
        must not write mpv state, announce itself, or stop B's file."""
        a, b = self.video("lost", live=False), self.video("won", live=False)
        announced = []
        self.pm.on_load_start = lambda info: announced.append(info)
        s = self.pm._open_start(a, 0)
        self.play(b)
        mark = len(self.pm.journal.entries())
        del announced[:]
        with self.assertRaises(player_module._StartEnded):
            self.pm._play_media(a, "http://example.invalid/lost.ts", 0,
                                start=s)
        self.assertIs(self.pm._video, b)
        self.assertEqual([], announced, "the lost start put up a spinner")
        self.assertFalse(
            [e for e in self.pm.journal.entries()[mark:]
             if e.startswith("mpv.cmd:stop") or e.startswith("mpv.play")],
            "the lost start touched mpv")

    def test_a_first_group_item_stopped_early_leaves_the_group_too(self):
        """C6: a local Stop during PlaybackInfo of a SyncPlay queue's first
        item releases SyncPlay, as `stop()` would."""
        self.pm.syncplay.join_group("group")
        for how in ("stopped", "failed"):
            film = self.video("group-first-" + how, live=False)
            released = []
            with mock.patch.object(self.pm, "_release_syncplay",
                                   lambda: released.append(1)):
                def answer(_real=film.get_playback_url, _how=how):
                    if _how == "failed":
                        raise RuntimeError("PlaybackInfo refused")
                    self.assertTrue(self.pm.request_stop())
                    return _real()
                film.get_playback_url = answer
                try:
                    self.pm.play(film, apply_memory=False)
                except RuntimeError:
                    pass
            self.assertEqual([1], released, how)

    def test_a_start_that_cannot_report_still_ends(self):
        """C9: the server half raising must not skip the rest."""
        for n in range(3):
            before = self.pushed_stopped()
            film = self.video("noreport%d" % n)
            with mock.patch.object(self.pm, "_end_unplayed",
                                   side_effect=RuntimeError("catalog")):
                self.stop_while_loading(film)
            self.assertIsNone(self.pm._video)
            self.assertEqual(before + 1, self.pushed_stopped(), n)
            self.pm.journal.order("ui.ended:cancelled", "test:pushed-stopped")

    def test_a_click_beats_the_automatic_advance(self):
        """C14: a song ends as a film is clicked; the click wins, and the
        advance gives way (owner, 2026-12-20: "User beats auto where
        possible")."""
        for in_flight in (False, True):
            with self.subTest(in_flight=in_flight):
                song = self.video("song-%s" % in_flight, live=False,
                                  has_next=True)
                song.parent.get_next = lambda: mock.Mock(
                    video=self.video("next"))
                self.play(song)
                if in_flight:       # a click's start, between mint and file
                    film = self.pm._open_start(self.video("clicked"), 0)
                    self.addCleanup(self.pm._close_start, film)
                self.assertTrue(self.pm._finished_lock.acquire(False))
                with mock.patch.object(self.pm, "play") as advance, \
                        mock.patch.object(player_module.settings,
                                          "auto_play", True):
                    self.pm.finished_callback(True, self.pm._play_epoch)
                self.assertEqual(not in_flight, advance.called,
                                 "the control did not advance" if not
                                 in_flight else "the advance beat the click")
                if self.pm._finished_lock.locked():
                    self.pm._finished_lock.release()

    def test_a_report_from_the_dead_mpv_marks_only_its_own_film(self):
        """`_report_stopped_offline` runs on a daemon thread; a start can
        have replaced the film by the time it reports."""
        old, new = self.video("old", live=False), self.video("new", live=False)
        self.play(old)
        self.pm._video = new                    # the start that overtook it
        with mock.patch.object(self.pm, "_record_progress") as record:
            self.pm._report_stopped_offline(old)
        self.assertTrue(self.pm._reporter.drain(5))
        self.assertTrue(old.stop_reported)
        self.assertFalse(getattr(new, "stop_reported", False),
                         "the new film was marked stopped")
        for call in record.call_args_list:
            self.assertIs(call.args[0], old,
                          "progress was recorded against the new film")


if __name__ == "__main__":
    unittest.main()
