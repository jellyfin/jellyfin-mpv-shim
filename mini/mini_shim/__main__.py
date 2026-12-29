"""Command line: login, logout, or (with no command) run."""

import argparse
import getpass
import logging
import os
import signal
import sys
import uuid
import warnings

from .config import load_login, load_settings, save_login
from .server import Server, ServerError, clean_address


def connect(settings, login):
    return Server(login["address"], login["device_id"], settings["device_name"],
                  login.get("token", ""), login.get("user_id", ""), settings["ca_file"])


def log_in(settings):
    old = load_login()
    try:
        address = clean_address(input("Server address (https://...): "))
    except ValueError as e:
        sys.exit(str(e))
    if address.startswith("http://"):
        print("WARNING: this is plain http. Anyone on the network between here and "
              "the server can read your password and login token.")
    login = {"address": address, "device_id": old.get("device_id") or uuid.uuid4().hex}
    server = connect(settings, login)
    try:
        server.request("GET", "/System/Info/Public")  # before asking for a password
        username = input("Username: ")
        # Refuse to continue on a terminal that would show the password.
        warnings.simplefilter("error", getpass.GetPassWarning)
        server.login(username, getpass.getpass("Password (hidden, never saved): "))
    except ServerError as e:
        sys.exit("Wrong username or password." if e.status == 401 else str(e))
    except getpass.GetPassWarning:
        sys.exit("Cannot hide the password on this terminal, so not asking for it.")
    save_login({**login, "token": server.token, "user_id": server.user_id})
    print("Logged in.")


def log_out(settings):
    login = load_login()
    if not login.get("token"):
        print("Not logged in.")
        return
    try:
        connect(settings, login).logout()
        print("Logged out.")
    except ServerError as e:
        if e.status != 401:
            print(f"Could not tell the server ({e}). Remove this device in the "
                  "Jellyfin dashboard to be sure its token stops working.")
    save_login({"device_id": login["device_id"]})


def main():
    parser = argparse.ArgumentParser(prog="mini_shim", description=__doc__)
    parser.add_argument("command", nargs="?", choices=["run", "login", "logout"],
                        default="run")
    command = parser.parse_args().command
    # requests, the websocket and mpv would each obey these. The token goes
    # straight to the server or nowhere.
    for name in list(os.environ):
        if name.lower() in ("http_proxy", "https_proxy", "all_proxy"):
            del os.environ[name]

    settings = load_settings()
    logging.basicConfig(format="%(asctime)s %(message)s", datefmt="%H:%M:%S")
    logging.getLogger("mini_shim").setLevel(
        logging.DEBUG if settings["debug"] else logging.INFO)

    if command == "logout":
        return log_out(settings)
    if command == "login" or not load_login().get("token"):
        log_in(settings)
        if command == "login":
            return

    from .app import App  # needs libmpv, which login and logout do not
    app = App(connect(settings, load_login()), settings)
    for name in (signal.SIGINT, signal.SIGTERM):
        signal.signal(name, lambda *_: app.events.put(("exit", (0,))))
    sys.exit(app.run())


if __name__ == "__main__":
    try:
        main()
    except (KeyboardInterrupt, EOFError):
        sys.exit("\nCancelled.")
