"""Playback behaviour, with real mpv and a fake Jellyfin server."""

import time
import unittest

import test_security
from test_security import ITEM, Case

OTHER = "b" * 32


class Playback(Case):
    cast = test_security.TokenGoesNowhereElse.cast

    def run_until(self, app, condition):
        end = time.monotonic() + 10
        while not condition() and time.monotonic() < end:
            try:
                name, args = app.events.get(timeout=0.1)
            except Exception:
                continue
            app.handle(name, args)
        self.assertTrue(condition())

    def stops(self, home):
        return [r for r in home.requests if r[1].endswith("/Stopped")]

    def test_closing_the_window_stops_and_the_next_cast_reopens_it(self):
        home = self.fake()
        app = self.cast(home)
        app.player.mpv.command("keypress", "q")
        self.run_until(app, lambda: app.player.mpv is None)
        self.assertIsNone(app.playing)
        self.assertEqual(len(self.stops(home)), 1)
        app.handle("remote", ("Play", {"ItemIds": [ITEM]}))
        self.run_until(app, lambda: app.playing.loaded)

    def test_next_and_previous_keys(self):
        app = self.cast(self.fake())
        app.handle("remote", ("Play", {"PlayCommand": "PlayLast", "ItemIds": [OTHER]}))
        app.player.mpv.command("keypress", ">")
        self.run_until(app, lambda: app.index == 1 and app.playing.loaded)
        app.player.mpv.command("keypress", "<")
        self.run_until(app, lambda: app.index == 0 and app.playing.loaded)

    def test_play_next_goes_in_front(self):
        app = self.cast(self.fake())
        third = "c" * 32
        app.handle("remote", ("Play", {"PlayCommand": "PlayLast", "ItemIds": [OTHER]}))
        app.handle("remote", ("Play", {"PlayCommand": "PlayNext", "ItemIds": [third]}))
        self.assertEqual(app.ids, [ITEM, third, OTHER])

    def test_an_unplayable_file_is_retried_as_a_transcode(self):
        home = self.fake()
        app = self.cast(home)
        del home.routes[f"/Videos/{ITEM}/stream"]
        with self.assertLogs("mini_shim", "INFO") as logs:
            app.handle("remote", ("Play", {"ItemIds": [ITEM]}))
            home.routes[f"/Items/{ITEM}/PlaybackInfo"] = {"MediaSources": [
                {"Id": ITEM, "TranscodingUrl": "/t.mka?ApiKey=x", "MediaStreams": []}]}
            home.routes["/t.mka"] = self.media
            self.run_until(app, lambda: app.playing.transcode and app.playing.loaded)
        self.assertIn("HTTP 404", str(logs.output))

    def test_a_dropped_connection_is_not_reported_as_watched(self):
        home = self.fake()
        app = self.cast(home)
        app.playing.source["RunTimeTicks"] = 3600 * 10_000_000
        app.on_ended(app.playing.entry, "finished")
        self.assertIsNone(app.playing)
        self.assertNotIn(b"36000000000", self.stops(home)[0][3])


if __name__ == "__main__":
    unittest.main()
