"""The mpv window. Events from mpv are passed on through `post(name, *args)`."""

import logging

import mpv

log = logging.getLogger("mini_shim.player")


def quoted(value):
    """A value for mpv's option lists, safe whatever characters it contains."""
    return f"%{len(value.encode())}%{value}"


class Player:
    def __init__(self, post, settings, token, ca_file):
        self.post = post
        self.settings = settings
        self.token = token
        self.ca_file = ca_file
        self.mpv = None
        self.position = None  # seconds into the current file, None until known

    def start(self):
        """Open mpv if it is not running (first use, or the window was closed)."""
        if self.mpv:
            return
        options = {"config": True}
        if self.settings["mpv_config_dir"]:
            options["config_dir"] = self.settings["mpv_config_dir"]
        p = mpv.MPV(log_handler=self._log, loglevel="error", idle=True, osc=True,
                    input_default_bindings=True, input_vo_keyboard=True,
                    fullscreen=self.settings["fullscreen"], **options)
        # mpv.conf has been read by now. What the shim depends on goes on top.
        p["idle"] = True
        p["keep-open"] = False
        p["ytdl"] = False
        p["load-unsafe-playlists"] = False
        # Media files may not point mpv at other files or addresses.
        p["access-references"] = False
        p["tls-verify"] = True
        p["tls-ca-file"] = self.ca_file
        # No following of redirects: mpv would send the token along.
        p["stream-lavf-o"] = {**(p["stream-lavf-o"] or {}), "max_redirects": "0"}

        p.event_callback("start-file")(self._on_start)
        p.event_callback("file-loaded")(lambda e: self.post("loaded"))
        p.event_callback("playback-restart")(lambda e: self.post("changed"))
        p.event_callback("end-file")(self._on_end)
        p.event_callback("shutdown")(lambda e: self.post("closed"))
        p.observe_property("time-pos", self._on_position)
        for name in ("pause", "mute", "volume", "aid", "sid"):
            p.observe_property(name, lambda *_: self.post("changed"))
        for key, name in ((">", "next"), ("NEXT", "next"),
                          ("<", "previous"), ("PREV", "previous")):
            # d = pressed down, p = pressed and released in one go
            p.register_key_binding(
                key, lambda state, *_, name=name: state[0] in "dp" and self.post(name))
        self.mpv = p

    def _log(self, level, prefix, text):
        log.warning("mpv %s: %s", prefix, text.strip().replace(self.token, "<token>"))

    def _on_start(self, event):
        self.position = None

    def _on_position(self, _name, value):
        if value is not None:
            self.position = value

    def _on_end(self, event):
        reason = {0: "finished", 4: "failed"}.get(event.data.reason)
        if reason:  # anything else is a stop or a replacement we asked for
            self.post("ended", event.data.playlist_entry_id, reason)

    def load(self, url, title, start, is_transcode):
        """Play one URL from our server. Returns mpv's id for it."""
        self.start()
        self.mpv["force-window"] = True  # no flicker between episodes
        self.mpv["pause"] = False
        # These apply to this file only. Keeping the token here means that if mpv
        # ever moves on to an address named inside a file, the token stays behind.
        options = {
            "http-header-fields": f'Authorization: MediaBrowser Token="{self.token}"',
            "resume-playback": "no",
            "start": str(max(0, start)),
            "force-media-title": title,
        }
        if is_transcode:
            # A transcode is a list of segments by nature. Only ffmpeg may read it;
            # mpv would otherwise retry a refused one as an ordinary playlist.
            options.update({"access-references": "yes", "demuxer": "lavf"})
        self.mpv.loadfile(url, **{k: quoted(v) for k, v in options.items()})
        return self.mpv.playlist[-1]["id"]

    def add_subtitle(self, url, title, language, select):
        """Add a subtitle file from our server. Returns its mpv track id."""
        before = {t["id"] for t in self.mpv.track_list if t["type"] == "sub"}
        try:
            self.mpv.command("sub-add", url, "select" if select else "auto",
                             title, language)
        except SystemError:
            log.warning("Could not load subtitles '%s'", title)
            return None
        after = {t["id"] for t in self.mpv.track_list if t["type"] == "sub"}
        return max(after - before, default=None)

    def stop(self):
        """Stop and hide the window."""
        if self.mpv:
            self.mpv.command("stop")
            self.mpv["force-window"] = False

    def close(self):
        if self.mpv:
            p, self.mpv = self.mpv, None
            p.terminate()
