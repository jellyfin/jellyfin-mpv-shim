"""Settings (config.json, yours to edit) and the saved login (login.json)."""

import json
import os
import socket
import sys
import tempfile
from pathlib import Path

DEFAULTS = {
    "device_name": "",          # name in the cast menu; empty = this computer's
    "fullscreen": True,
    "autoplay_next": True,
    "max_bitrate_mbps": 0,      # 0 = no limit
    "force_transcode": False,
    "ca_file": "",              # extra: your own CA certificate, for private HTTPS
    "mpv_config_dir": "",       # empty = mpv's normal folder
    "debug": False,
}


def config_dir():
    if os.environ.get("MINI_SHIM_CONFIG"):
        return Path(os.environ["MINI_SHIM_CONFIG"])
    if sys.platform == "win32":
        base = Path(os.environ["APPDATA"])
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support"
    else:
        base = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    return base / "jellyfin-mini-shim"


def write_private(path, data):
    """Write JSON that only this user can read, replacing the file in one step."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    # mkstemp creates the file as 0600, so it is never readable by others.
    fd, tmp = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
        os.replace(tmp, path)
    except BaseException:
        os.unlink(tmp)
        raise


def load_settings():
    path = config_dir() / "config.json"
    if not path.exists():
        write_private(path, DEFAULTS)
    try:
        saved = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as e:
        sys.exit(f"{path} is not valid JSON: {e}")
    unknown = set(saved) - set(DEFAULTS)
    if unknown:
        print(f"Ignoring unknown settings in {path}: {', '.join(sorted(unknown))}")
    settings = {k: saved.get(k, default) for k, default in DEFAULTS.items()}
    settings["device_name"] = settings["device_name"] or socket.gethostname()
    if settings["ca_file"] and not os.path.isfile(settings["ca_file"]):
        sys.exit(f"ca_file does not exist: {settings['ca_file']}")
    return settings


def load_login():
    try:
        return json.loads((config_dir() / "login.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}


def save_login(login):
    write_private(config_dir() / "login.json", login)
