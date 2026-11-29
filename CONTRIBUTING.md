# Contributing to Jellyfin MPV Shim

Thank you for interest in contributing to this project! Contributing is the best way to have functionality
quickly added to the project.

## Getting Started

Start with [STARTHERE.md](STARTHERE.md): the common commands, the shape of the application, the rules that
apply across the tree, and which document in `docs/` to read before working on each subsystem. If your tools
expect a `CLAUDE.md` or `AGENTS.md`, a local symlink to `STARTHERE.md` works; `CLAUDE.md` is already gitignored.

## AI-Assisted Contributions

If you use AI tools and submit PRs, please ensure that at a minimum, a hand-written summary of intent is provided and you manually test your changes first. Don't blindly submit AI-assisted PRs without testing or understanding of what the change does. Please remember the human. If you paste unhelpful or inaccurate AI responses verbatim back at a maintainer asking you a question, that may result in your changes being rejected. Please declare AI usage on PRs (Claude's default Co-Authored-By is enough).

## Issues

Feel free to create an issue for any problems or feature requests. Please include as much information as
possible and be sure to check to make sure you aren't creating a duplicate issue. [Providing log messages](https://github.com/iwalton3/jellyfin-mpv-shim/wiki/Sending-Logs) is also important. Logs are sanitized by default, but you may want
to review them. If you send other data, for instance a screenshot of MPV's information dialog, please
be sure that there are no `api_key` values in the information you are sharing.

## Adding Major Features

The core use-case of this application is to allow someone to cast media from their Jellyfin server to MPV.
The most basic version of this is command-line only. I would like to retain this "degraded" mode of operation
regardless of what features are added, despite the default (provided the required dependencies are installed)
being to run with a system tray and GUI.

If you would like to add additional features that disrupt or make the command-line workflow impossible, please
allow the features to be disabled from the config file. For instance, the GUI and CLI are two separate modules
that are swapped between depending on the situation.

## Adding Dependencies

One of the major concerns with this project is allowing it to run on as many platforms as possible. Currently,
the project is designed to run on Windows, Linux, and macOS. Currently the project is packaged using PIP for
macOS and Linux and PyInstaller for Windows. Additionally, I want the project to have as long of a life as possible.
If a dependency becomes uninstallable or prone to crashing, I would like to avoid the project being broken.

If you wish to add a dependency, please gracefully handle the dependency not being installed. This is the
policy I've used for most dependencies. If you cannot make a dependency optional, please contact me before
starting development on a feature. If you PR a feature with required dependencies, I may refactor them into
optional ones.

Current Dependencies:
 - `python-mpv` - Provides `libmpv` playback backend.
 - `python-mpv-jsonipc` - Provides `mpv` playback backend. (First-Party)
 - `jellyfin-apiclient-python` - Provides API client to Jellyfin. (First-Party)
 - `requests` - HTTP for everything outside the API client.
 - `pillow` - Rasterizes the in-player library browser, the playback HUD, the cast screen and trickplay thumbnails. **Required** since those replaced the Tk UI: without it the app can only fall back to the CLI, which is a different product rather than a degraded one.
 - `pywin32` - Allows window management on Windows. (Optional)
 - `pystray` - Provides the systray icon. (Optional, `[systray]`)
 - `pypresence` - Used for Discord Rich Presence integration. (Optional)
 - `cryptography` - Reads the CA and client certificate files a server can be given. (Optional, `[certificates]`)

## Project Overview

 - `action_thread.py` - Thread to process events for the player from key input.
 - `bulk_subtitle.py` - Manages full-season bulk subtitle updates from the player menu.
 - `cli_mgr.py` - Command-line UI provider if GUI is not available or disabled.
 - `clients.py` - Manages auth tokens and Jellfyin client connections.
 - `conf.py` - The configuration file object. Contains configuration defaults and support code.
 - `conffile.py` - Generic module for getting settings folder locations on different platforms.
 - `constants.py` - Constant values for the application that apply to multiple modules.
 - `event_handler.py` - Handles remote control events from the Jellyfin websocket connection.
 - `tray.py` - Provides the systray icon (its own process; pystray needs the main thread on macOS).
 - `mpvtk_browser/ui.py` - Hosts the in-window library browser as a `user_interface`.
     - Note: This is a mess of `multiprocessing` processes and event threads to work around various bugs/issues.
 - `i18n.py` - Contains the application translation helpers. Many modules import the `_` function for user-facing strings.
 - `log_utils.py` - This implements logging routines, particularly managing the logger and sanitizing log messages.
 - `media.py` - Contains classes that manage media and playlists from Jellyfin.
 - `menu.py` - Implements the menu interface for changing options and playback parameters.
     - This works by drawing the menu as text on MPV and responding to keypress/remote control events.
 - `mouse.lua` - This is an MPV lua script that provides mouse events to MPV Shim for the menu.
 - `mpv_shim.py` - The main entry-point for the application.
     - Note: `run.py` is the entry-point for running in development and PyInstaller.
 - `player.py` - Implements player logic that controls MPV. Also owns the media playlist objects.
 - `rich_presence.py` - Module which implements Discord Rich Presence integration.
 - `svp_integration.py` - Implements SVP API and menu functionality for controlling SVP.
 - `syncplay.py` - Implements the SyncPlay time syncing events and algorithms.
     - Note that time syncing with the server is [part of the api client](https://github.com/jellyfin/jellyfin-apiclient-python/blob/master/jellyfin_apiclient_python/timesync_manager.py).
 - `timeline.py` - Thread to trigger playback events to the Jellyfin server.
     - Note: `player.py` is where the actual response is created.
 - `update_check.py` - Implements update checking, notifications, and the menu option to open the release page.
 - `utils.py` - Contains the playback profile and various utilities for other modules.
 - `video_profile.py` - Implements support for shader pack option profiles and related menu items.
 - `win_utils.py` - Implements window management workarounds for Windows.
 - `mpvtk_browser/cast.py` - The "ready to cast" screen: a browser route that bakes backdrop + gradient + text into one full-window bitmap (mpvtk + Pillow). Was `display_mirror.py`, which owned the mpv window itself and so could not coexist with the browser.
 - `integration` - This contains the appstream metadata, icons, and desktop files used in the Flatpak version.
 - `default_shader_pack` - This is where the `gen_pkg.sh` script installs the [default-shader-pack](https://github.com/iwalton3/default-shader-pack).

## Building the Project

See [docs/development.md](docs/development.md).

## macOS Work

If you have access to a machine running macOS and can work on this project, you may be able to greatly improve
the experience for macOS users. There may be open issues for macOS that only you can work on. It would also be nice
to find a better way to make this application available for macOS users, as the current procedure is a pain.
