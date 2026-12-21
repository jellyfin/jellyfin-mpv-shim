"""What each window primitive writes, from each state the window can be in.

The characterisation behind the window-mode refactor (plan
2026-11-21-mpv-ownership-refactor, L7a): before the writers move into one
function, today's writes are pinned here, per primitive and per state.
**Writes and non-writes both**: the primitives write deltas -- `browse_yield`
must not touch `force_window` or `keep_open` while a start is still opening
-- so an assertion about where the window ends up could not see a write the
refactor added.

Each state is reached through the real transitions (a start held in its
load, a finished one, a picture), never by setting the player's flags, so
the table survives the flags being replaced. The comparison is on the
window's own properties only, in order, which is the one place in this
suite an equality on the journal is the point (docs/testing.md section 5).
"""
import os
import sys
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
# ...and the repo root, for a script run (see test_lifecycle.py).
sys.path.insert(0, os.path.dirname(os.path.dirname(
    os.path.dirname(os.path.abspath(__file__)))))

import _harness as h  # noqa: E402

player = h.import_player_with_fake_mpv()

#: The window's properties, as the journal spells them.
WINDOW = ("keepaspect", "force_window", "background", "keep_open",
          "image_display_duration")


def _video(item_id="v1", audio=False):
    from tests.integration.test_player_state_machine import FakeVideo

    video = FakeVideo(item_id=item_id)
    video.item = ({"MediaType": "Audio", "Type": "Audio"} if audio
                  else {"MediaType": "Video"})
    video.get_proper_title = lambda: "A Title"
    video.get_current_streams = lambda: (None, None)
    return video


class _Window:
    """A player whose window is driven only through its public transitions."""

    def __init__(self, test):
        self.test = test
        self.pm = h.build_player(player, test=test)
        self.pm.action_trigger = threading.Event()
        self.pm.timeline_trigger = threading.Event()
        self.pm.mpvtk_active = True
        self.pm.menu.is_menu_shown = False
        for key, value in (("playback_timeout", 2),
                           ("thumbnail_enable", False),
                           ("fullscreen", False)):
            patch = mock.patch.object(player.settings, key, value)
            patch.start()
            test.addCleanup(patch.stop)

    # -- states ---------------------------------------------------------

    def library(self):
        self.pm.set_browse_window(True)

    def play(self, audio=False):
        self.library()
        timer = threading.Timer(
            0.05, lambda: self.pm._player.fire_property("duration", 100.0))
        timer.daemon = True
        timer.start()
        self.test.addCleanup(timer.cancel)
        self.pm._play_media(_video(audio=audio), "http://x.invalid/s.mkv",
                            is_initial_play=True)
        if not audio:
            self.pm.browse_yield()   # what the browser does on the playstate

    def loading(self):
        """A start parked in its load wait; returns its release."""
        self.library()
        mark = len(self.pm.journal.entries())
        thread = threading.Thread(
            target=self.pm._play_media,
            args=(_video(), "http://x.invalid/s.mkv"),
            kwargs={"is_initial_play": True}, daemon=True)
        thread.start()
        deadline = time.monotonic() + 5
        while not any(e.startswith("mpv.play")
                      for e in self.pm.journal.entries()[mark:]):
            self.test.assertLess(time.monotonic(), deadline,
                                 "the start never handed mpv the file")
            time.sleep(0.005)

        def finish(succeed):
            if succeed == "fail":
                self.pm._load_failed.set()      # mpv refused the file
            elif succeed:
                self.pm._player.fire_property("duration", 100.0)
            else:
                self.pm.cancel_load()
            thread.join(5)
            self.test.assertFalse(thread.is_alive())

        return finish

    def picture(self):
        self.library()
        self.test.assertTrue(self.pm.show_picture("/x.invalid/page.png"))

    # -- the record -----------------------------------------------------

    def writes(self, action):
        """The window writes (and `stop`s) ``action`` makes, in order."""
        mark = len(self.pm.journal.entries())
        action()
        out = []
        for entry in self.pm.journal.entries()[mark:]:
            if entry.startswith("mpv.set:"):
                name = entry[len("mpv.set:"):].split("=", 1)[0]
                if name in WINDOW:
                    out.append(entry[len("mpv.set:"):])
            elif entry == "mpv.cmd:stop":
                out.append("stop")
        return out


# (state, primitive) -> today's writes, as a run at c6c7d414e printed them
# (identical on both legs). "|" separates what the primitive wrote from what
# the start then did when it was cancelled.
#
# Two rows are pinned as they are and are not endorsements: from mid-load,
# "clear picture" applies the whole library window over the start while
# "reset view" leaves the window alone (do-not-fix F15's asymmetry), and
# "show picture" loads the page over the file being opened.
EXPECTED = {
    ('library', 'browse on'): ['keepaspect=False', "background='color'", 'force_window=True', 'keep_open=True', "image_display_duration='inf'"],
    ('library', 'browse on, no page'): ['keepaspect=False', "background='color'", 'force_window=True', 'keep_open=True', "image_display_duration='inf'"],
    ('library', 'browse off'): ['keepaspect=True', 'image_display_duration=1', 'keep_open=False', 'force_window=False', 'stop'],
    ('library', 'yield'): ['keepaspect=True', "background='tiles'"],
    ('library', 'show picture'): ['keepaspect=True', "image_display_duration='inf'", 'keep_open=True'],
    ('library', 'clear picture'): ['keepaspect=False', 'keepaspect=False', "background='color'", 'force_window=True', 'keep_open=True', "image_display_duration='inf'"],
    ('library', 'reset view'): ['keepaspect=False'],
    ('video', 'browse on'): ['keepaspect=False', "background='color'", 'force_window=True', 'keep_open=True', "image_display_duration='inf'"],
    ('video', 'browse on, no page'): ['keepaspect=False', "background='color'", 'force_window=True', 'keep_open=True', "image_display_duration='inf'"],
    ('video', 'browse off'): ['keepaspect=True', 'image_display_duration=1', 'keep_open=False'],
    ('video', 'yield'): ['keepaspect=True', "background='tiles'"],
    ('video', 'show picture'): [],
    ('video', 'clear picture'): [],
    ('video', 'reset view'): [],
    ('audio', 'browse on'): ['keepaspect=False', "background='color'", 'force_window=True', 'keep_open=True', "image_display_duration='inf'"],
    ('audio', 'browse on, no page'): ['keepaspect=False', "background='color'", 'force_window=True', 'keep_open=True', "image_display_duration='inf'"],
    ('audio', 'browse off'): ['keepaspect=True', 'image_display_duration=1', 'keep_open=False'],
    ('audio', 'yield'): ['keepaspect=True', "background='tiles'"],
    ('audio', 'show picture'): ['stop', 'keepaspect=True', "image_display_duration='inf'", 'keep_open=True'],
    ('audio', 'clear picture'): [],
    ('audio', 'reset view'): [],
    ('picture', 'browse on'): ["background='color'", 'force_window=True', 'keep_open=True', "image_display_duration='inf'"],
    ('picture', 'browse on, no page'): ['keepaspect=False', "background='color'", 'force_window=True', 'keep_open=True', "image_display_duration='inf'", 'stop'],
    ('picture', 'browse off'): ['keepaspect=True', 'image_display_duration=1', 'keep_open=False', 'force_window=False', 'stop'],
    ('picture', 'yield'): ['keepaspect=True', "background='tiles'"],
    ('picture', 'show picture'): ['keepaspect=True', "image_display_duration='inf'", 'keep_open=True'],
    ('picture', 'clear picture'): ['keepaspect=False', 'keepaspect=False', "background='color'", 'force_window=True', 'keep_open=True', "image_display_duration='inf'", 'stop'],
    ('picture', 'reset view'): ['keepaspect=False'],
    ('loading', 'browse on'): ['keepaspect=False', "background='color'", 'force_window=True', 'keep_open=True', "image_display_duration='inf'", '|', 'stop'],
    ('loading', 'browse on, no page'): ['keepaspect=False', "background='color'", 'force_window=True', 'keep_open=True', "image_display_duration='inf'", '|', 'stop'],
    ('loading', 'browse off'): ['keepaspect=True', 'image_display_duration=1', 'keep_open=False', '|', 'stop'],
    ('loading', 'yield'): ['keepaspect=True', "background='tiles'", '|', 'stop'],
    ('loading', 'show picture'): ['keepaspect=True', "image_display_duration='inf'", 'keep_open=True', '|', 'stop'],
    ('loading', 'clear picture'): ['keepaspect=False', "background='color'", 'force_window=True', 'keep_open=True', "image_display_duration='inf'", '|', 'stop'],
    ('loading', 'reset view'): ['|', 'stop'],
}

STATES = ("library", "video", "audio", "picture", "loading")
PRIMITIVES = {
    "browse on": lambda pm: pm.set_browse_window(True),
    "browse on, no page": lambda pm: pm.set_browse_window(True, page=False),
    "browse off": lambda pm: pm.set_browse_window(False),
    "yield": lambda pm: pm.browse_yield(),
    "show picture": lambda pm: pm.show_picture("/x.invalid/other.png"),
    "clear picture": lambda pm: pm.clear_picture(),
    "reset view": lambda pm: pm.reset_picture_view(),
}


class EachPrimitiveFromEachStateTest(unittest.TestCase):

    def _observe(self, state, name):
        win = _Window(self)
        finish = None
        if state == "library":
            win.library()
        elif state == "video":
            win.play()
        elif state == "audio":
            win.play(audio=True)
        elif state == "picture":
            win.picture()
        elif state == "loading":
            finish = win.loading()
        if name == "browse off":
            win.pm.mpvtk_active = False      # the minimize clears it first
        got = win.writes(lambda: PRIMITIVES[name](win.pm))
        if finish is not None:
            # And what the start then does with what was asked meanwhile.
            got += ["|"] + win.writes(lambda: finish(False))
        return got

    def test_today(self):
        table = {}
        for state in STATES:
            for name in PRIMITIVES:
                with self.subTest(state=state, primitive=name):
                    table[(state, name)] = self._observe(state, name)
        if not EXPECTED:
            self.fail("no expectations yet; today's table:\n" + "\n".join(
                "    (%r, %r): %r," % (s, n, w)
                for (s, n), w in table.items()))
        for key, want in EXPECTED.items():
            with self.subTest(state=key[0], primitive=key[1]):
                self.assertEqual(want, table[key])


class AStartOverAPageTest(unittest.TestCase):

    def test_a_cancelled_one_says_the_window_is_free(self):
        """The reader's page went with the film that replaced it. Asking
        during the start only gets "busy"."""
        win = _Window(self)
        told = []
        win.pm.on_playstate = lambda p: told.append(bool(p.get("stopped")))
        win.picture()
        for _round in range(3):
            finish = win.loading()
            self.assertIsNone(win.pm.set_browse_window(True))
            del told[:]
            finish(False)
            deadline = time.monotonic() + 5
            while not told and time.monotonic() < deadline:
                time.sleep(0.005)
            self.assertEqual([True], told[-1:], "nobody was told")
            self.assertIs(True, win.pm.set_browse_window(True))
            win.pm.show_picture("/x.invalid/page.png")

    def test_a_failed_one_says_so_too(self):
        """do-not-fix F70: the start failed rather than being cancelled, and
        nobody had asked for the window while it ran."""
        win = _Window(self)
        told = []
        win.pm._notify_load_error = lambda *a, **k: None
        win.pm.on_playstate = lambda p: told.append(bool(p.get("stopped")))
        win.picture()
        for _round in range(3):
            finish = win.loading()
            del told[:]
            finish("fail")
            deadline = time.monotonic() + 5
            while not told and time.monotonic() < deadline:
                time.sleep(0.005)
            self.assertEqual([True], told[-1:], "nobody was told")
            win.pm.set_browse_window(True)
            win.pm.show_picture("/x.invalid/page.png")

    def test_the_page_is_not_lost_before_the_start_is_loading(self):
        """A claim in that stretch would have the reader load its page over
        the film."""
        win = _Window(self)
        win.picture()
        answers = []
        real = win.pm.resume_colorspace_hint

        def between():
            answers.append(win.pm.set_browse_window(True))
            real()

        for _round in range(3):
            win.pm.resume_colorspace_hint = between
            finish = win.loading()
            finish(False)
            win.pm.resume_colorspace_hint = real
            win.pm.set_browse_window(True)
            win.pm.show_picture("/x.invalid/page.png")
        self.assertEqual([None] * 3, answers)


if __name__ == "__main__":
    unittest.main()
