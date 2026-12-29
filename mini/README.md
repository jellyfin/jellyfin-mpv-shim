# Jellyfin Mini Shim

Cast from any Jellyfin app to mpv on this computer. That is all it does: one server,
one user, no library browser.

## Use it

You need Python 3.10 or newer and mpv's library (`libmpv2` on Debian and Ubuntu, `mpv`
on Arch, Fedora's `mpv-libs`, or Homebrew; on Windows, put `libmpv-2.dll` on your PATH).
From this folder:

```bash
python3 -m venv venv
```
```bash
venv/bin/pip install -r requirements.txt
```
```bash
venv/bin/python -m mini_shim
```

The first run asks you to log in. After that, pick this computer from the cast menu in
Jellyfin. `python -m mini_shim login` switches account or server, and
`python -m mini_shim logout` makes the server forget the login. Stop it with Ctrl+C.

mpv uses your own `mpv.conf`, scripts and keys. `<` and `>` go to the previous and next
item. Closing the window stops playback; the next cast opens it again.

## Settings

`config.json` is created on the first run, in `~/.config/jellyfin-mini-shim` (Linux),
`~/Library/Application Support/jellyfin-mini-shim` (macOS) or
`%APPDATA%\jellyfin-mini-shim` (Windows).

| Setting | Default | Meaning |
|---|---|---|
| `device_name` | computer's name | Name in the cast menu |
| `fullscreen` | `true` | Start in fullscreen |
| `autoplay_next` | `true` | Go on to the next item |
| `max_bitrate_mbps` | `0` | Ask the server to convert anything above this; 0 = no limit |
| `force_transcode` | `false` | Always let the server convert |
| `ca_file` | | Your CA certificate, if your server uses a private one |
| `mpv_config_dir` | mpv's own | Another folder for `mpv.conf` |
| `debug` | `false` | More messages |

## Security

What the code enforces. The tests in `tests/` cover these rules.

- The password is typed at a hidden prompt and never saved. The login token is saved in
  `login.json`, readable only by you (on Windows, as private as your user folder).
- The token is sent to your server only, in a header, never in a URL or a log message.
  Redirects are refused. Subtitles hosted on other sites are skipped.
- HTTPS certificates are always checked, by mpv too, whatever `mpv.conf` says. There is
  no switch to turn that off. You get a warning if you log in over plain `http://`.
- Remote commands can only do what is on a fixed list. Nothing runs a shell command.
- It opens no ports and contacts nothing but your server. Proxy settings from the
  environment are ignored.
- Media files that try to send mpv to other files or addresses are not opened.

What it cannot do:

- Protect you from a hacked Jellyfin server or a malicious media file. Keep mpv updated.
- Stop others who can use your Jellyfin account, or whom the server lets control your
  devices, from casting to you.
- Protect the token from other programs running as you, or vouch for your own mpv
  scripts and settings.

## Tests

They need `ffmpeg` and `openssl`.

```bash
venv/bin/python -m unittest discover tests
```
