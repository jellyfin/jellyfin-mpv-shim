from jellyfin_apiclient_python import JellyfinClient
from jellyfin_apiclient_python.connection_manager import CONNECTION_STATE
from .conf import settings
from . import conffile
from .users import userManager
from getpass import getpass
from .constants import (CAPABILITIES, CLIENT_VERSION, USER_APP_NAME,
                        USER_AGENT, APP_NAME, CONNECT_BUSY,
                        CONNECT_SIGNED_OUT, CONNECT_UNREACHABLE,
                        CONNECT_WRONG_SERVER,
                        LOCAL_ANSWERED, LOCAL_BUSY, LOCAL_NOT_ANSWERING,
                        LOCAL_WRONG_SERVER, REAUTH_WRONG_SERVER)
from .sign_in import ADDRESS, Attempt, SignInSlot
from .utils import answering_server, resolved_host_is_private
from .i18n import _

import os.path
import sys
import json
import uuid
import time
import logging
import re
import threading

import socket
import ipaddress
from collections import OrderedDict
from urllib.parse import urlparse


# Get all local IPv4 addresses for host machine
def get_local_ips():
    local_ips = []
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("8.8.8.8", 80))
            local_ips.append(ipaddress.ip_address(s.getsockname()[0]))
    except OSError:
        pass

    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = ipaddress.ip_address(info[4][0])
            if ip not in local_ips and ip.is_private:
                local_ips.append(ip)
    except socket.gaierror:
        pass

    return local_ips


def _parse_url(url):
    """``urlparse``, or None for what it raises on: a typed `http://[bad]`
    reaches here from saved logins too, and none of the callers can do more
    about it than treat it as having no host."""
    try:
        return urlparse(url or "")
    except ValueError:
        return None


# Extract hostname/IP from a URL.
def extract_host(url):
    parsed = _parse_url(url)
    return parsed.hostname if parsed else None  # strips the port too


# Check if string is valid IPv4 address
def is_ipv4(host):
    try:
        ipaddress.IPv4Address(host)
        return True
    except ipaddress.AddressValueError:
        return False


# Check if host IP is on the same subnet as any local IP
def is_local_subnet(host, local_ips, prefix_length=24):
    try:
        target_ip = ipaddress.IPv4Address(host)
    except ipaddress.AddressValueError:
        return False

    if not target_ip.is_private:
        return False

    for local_ip in local_ips:
        net = ipaddress.ip_network(f"{local_ip}/{prefix_length}", strict=False)
        if target_ip in net:
            return True
    return False


log = logging.getLogger("clients")
path_regex = re.compile(r"^(https?://)?(?:(\[[^/]+\])|([^/:]+))(:[0-9]+)?(/.*)?$")

# How often to poll the server while waiting for the user to authorize a
# Quick Connect request, and how long to keep polling before giving up.
QUICK_CONNECT_POLL_SECS = 3
QUICK_CONNECT_TIMEOUT_SECS = 300

# After the cast-session verifier's fast retries give up, keep retrying the
# dropped server with exponential backoff for this long before surrendering
# to the periodic health check (which may be disabled entirely).
VERIFY_RETRY_WINDOW_SECS = 600

# How long `_reconnect` waits for a connect that is already running for the
# same login, which is on the addresses and token from before the change.
RECONNECT_WAIT_SECS = 30


class QuickConnectError(Exception):
    """Raised when a Quick Connect login cannot be completed.

    The message is user-facing (already translated) so callers can surface it
    directly in the CLI or GUI.
    """

from typing import Any, Callable, Optional


#: What an address literally is, least public first (`address_rank`).
RANK_LAN, RANK_TAILSCALE, RANK_PUBLIC = 0, 1, 2

#: Tailscale's ranges. The second is also private to `ipaddress`, so this is
#: asked first. Other carriers and VPNs use the first one too.
_TAILSCALE_NETS = (ipaddress.ip_network("100.64.0.0/10"),
                   ipaddress.ip_network("fd7a:115c:a1e0::/48"))


def address_rank(url):
    """How public an address is, by its **literal** host.

    A hostname is always public, whatever it resolves to: a public name that
    loops back through the router (hairpin NAT) is exactly what must not
    count as local (owner, #873). No lookup, so the answer is the same on
    every network, which is what lets it sort a saved pair.
    """
    try:
        ip = ipaddress.ip_address(extract_host(url))
    except ValueError:
        return RANK_PUBLIC
    if any(ip.version == net.version and ip in net
           for net in _TAILSCALE_NETS):
        return RANK_TAILSCALE
    return RANK_LAN if ip.is_private else RANK_PUBLIC


def _scheme(url):
    parsed = _parse_url(url)
    return (parsed.scheme if parsed else "").lower()


def local_route_allowed(cred):
    """May ``cred``'s ``local_address`` be tried, before any probe?

    The rule (#873, owner 2026-12-12): an http local route under an https
    server needs the user's consent (``allow_insecure_local``) and a private
    or Tailscale address. Any such address, wherever this machine is: it is
    the probe that decides whether this server is the one answering there.
    Anything else -- an https local route, or a server that is http anyway --
    needs no consent.
    """
    local = (cred.get("local_address") or "").rstrip("/")
    address = (cred.get("address") or "").rstrip("/")
    if not local or local == address:
        return False
    if _scheme(address) == "https" and _scheme(local) != "https":
        return (bool(cred.get("allow_insecure_local"))
                and address_rank(local) < RANK_PUBLIC)
    return True


def needs_consent(cred):
    """Would ``cred``'s ``local_address`` be usable, if the user allowed an
    unencrypted one?"""
    return (not local_route_allowed(cred)
            and local_route_allowed(dict(cred, allow_insecure_local=True)))


def is_login_server(cred, server_id):
    """Is ``server_id`` the server this login's token may go to?"""
    return bool(server_id) and server_id == cred.get("Id")


#: How long a saved address on this network has to answer before the home
#: address is tried (owner, 2026-12-13).
ADDRESS_HEAD_START_SECS = 2


def address_is_home(cred, probe, on_lan):
    """Is the saved address itself on this network, and alive? Asked on a
    thread, because a name lookup takes no timeout and a name that only half
    resolves at home is the case this is for."""
    address = cred.get("address")
    if not address:
        return False
    home = []

    def ask():
        try:
            home.append(on_lan(address) is True
                        and is_login_server(cred, probe(address)))
        except Exception:
            log.debug("Could not ask %s", address, exc_info=True)

    asking = threading.Thread(target=ask, name="address-is-home", daemon=True)
    asking.start()
    asking.join(ADDRESS_HEAD_START_SECS)
    return bool(home and home[0])


def routes_for(cred, probe, on_lan=None):
    """The addresses to try for one saved login, in order.

    Owner's rule (2026-11-22): **if the saved address is itself on this
    network** -- ``on_lan(address)``, the same resolves-to-a-private-address
    question the server icon asks -- it is used and nothing else is tried,
    http or https; a reverse proxy on the LAN is not routed around. Unless it
    does not answer (owner, 2026-12-13: split-horizon DNS, a router that does
    not hairpin). Otherwise the local route goes first when it is allowed and
    answers as this server, then the saved address. ``probe(url)`` returns
    the ServerId at ``url`` or None; it is what stops the token going to
    whatever else sits at a LAN IP on some other network that reuses the
    range."""
    address = cred.get("address")
    routes = []
    if local_route_allowed(cred):
        if on_lan is not None and address_is_home(cred, probe, on_lan):
            return [address]
        local = cred["local_address"].rstrip("/")
        try:
            answered = probe(local)
        except Exception:
            answered = None
        if is_login_server(cred, answered):
            routes.append(local)
    if address:
        routes.append(address)
    return routes


def same_address(a, b):
    """Do two URLs name one door? The apiclient drops a default port and we
    add one, so `http://h:80` and `http://h` both get saved for the same."""
    def key(url):
        parsed = _parse_url(url)
        try:
            port = parsed.port
        except (AttributeError, ValueError):
            return url
        scheme = parsed.scheme.lower()
        return (scheme, parsed.hostname,
                port or {"http": 80, "https": 443}.get(scheme),
                parsed.path.rstrip("/"))
    return bool(a and b) and key(a) == key(b)


def merge_addresses(address, local_address, new_address):
    """Fold a newly signed-in ``new_address`` into a login that already has
    ``address`` (and maybe ``local_address``). Returns the pair to keep.

    The more public of the two (`address_rank`) is the address and the other
    the home one, whichever came first. Two of the same kind: the newer
    replaces the older. So a third kind replaces one of the pair; two
    addresses per login is the model.
    """
    new, old = address_rank(new_address), address_rank(address)
    if new < old:
        return address, new_address
    if new > old:
        return new_address, address
    return new_address, local_address


# Keys written onto the server credential dicts at runtime to track live
# connection state. They are only meaningful for the current session, so they
# must be stripped before persisting to users.json — a stale "connected: true"
# from a previous run is misleading. Loading tolerates their presence.
VOLATILE_CREDENTIAL_KEYS = frozenset({"connected", "cast_ready"})


def clean_credentials_for_save(credentials):
    """Return a copy of the credentials list with volatile runtime keys removed.

    Copies each server dict so the live dicts (which other threads read) are
    left untouched.
    """
    cleaned = []
    for server in credentials:
        cleaned.append(
            {k: v for k, v in server.items() if k not in VOLATILE_CREDENTIAL_KEYS}
        )
    return cleaned


def expo(max_value: Optional[int] = None):
    n = 0
    while True:
        a = 2**n
        if max_value is None or a < max_value:
            yield a
            n += 1
        else:
            yield max_value


#: How long the command line waits at "Server URL:" when it has saved logins
#: and none of them connected, before it carries on and leaves them to the
#: health check (owner, 2026-12-19).
CLI_PROMPT_WAIT_SECS = 60


def _stdin_is_terminal():
    try:
        return bool(sys.stdin) and sys.stdin.isatty()
    except (AttributeError, ValueError, OSError):
        return False


def _wait_for_typing(secs):
    """True once something is typed, False after ``secs``. No reader thread:
    one still blocked on stdin would race the `Username:` and password
    prompts that follow."""
    if os.name == "nt":
        import msvcrt

        deadline = time.monotonic() + secs
        while time.monotonic() < deadline:
            if msvcrt.kbhit():
                return True
            time.sleep(0.1)
        return False
    import select

    try:
        return bool(select.select([sys.stdin], [], [], secs)[0])
    except (OSError, ValueError):
        return True  # cannot wait on it: just ask


class PeriodicHealthCheck(threading.Thread):
    def __init__(self, callback):
        self.halt = False
        self.trigger = threading.Event()
        self.callback = callback

        threading.Thread.__init__(self, daemon=True)

    def stop(self):
        self.halt = True
        self.trigger.set()
        # Bounded: a check parked in /Sessions under a stalled network runs
        # ~80 s, which outlived exit_watchdog's deadline. A daemon, and a
        # check that ends after this sees halt; tests/test_health_check_stop.py.
        self.join(1.0)

    def run(self):
        while not self.halt:
            if not self.trigger.wait(settings.health_check_interval):
                try:
                    self.callback()
                except Exception:
                    log.exception("Client health check failed.")


class ClientManager(object):
    #: ``(uuid)``: a login has a home address that answers as its server, and
    #: only the user can say whether it may be used (`unasked_home_address`).
    #: Set by the GUI. None is the command line, which has nobody to ask, so
    #: nothing is looked up and the address stays unused.
    on_home_address: Optional[Callable[[str, str, str], Any]] = None

    #: --accept-server: `connect_client`'s ``server_id`` for every connect,
    #: because the command line has nobody to press "Try Anyway".
    accept_server_id = None

    def __init__(self):
        self.callback = lambda client, event_name, data: None
        # Fired when a server's status changes outside a direct user action —
        # e.g. the background cast-session verifier confirms or gives up — so
        # the UI can refresh the servers list. Set by the GUI.
        self.on_servers_changed = lambda: None
        # Fired when a server actually (re)connects in the background (health
        # check, websocket reconnect). Distinct from on_servers_changed: this
        # one means a server became BROWSABLE, so the GUI must push the full
        # servers payload (rebuild the browse source / switcher), not just a
        # status badge. Set by the GUI.
        self.on_server_connected = lambda: None
        self.credentials = []
        self.clients = {}
        self.usernames = {}
        # Guards registry state (clients dict, the _connecting reservations).
        # Never held across network I/O — see connect_client.
        self._client_lock = threading.RLock()
        # Server uuids with a connect in flight, so concurrent connectors
        # (health check vs websocket reconnect) don't build duplicates.
        self._connecting = set()
        # Notified when one of those is over.
        self._connect_over = threading.Condition(self._client_lock)
        # Server uuids whose home address is being looked at right now.
        self._home_checks = set()
        # Server uuids the user removed. A health-check tick that captured the
        # credentials list before the removal could otherwise re-register the
        # deleted server (a zombie session that outlives its credential).
        # Cleared by a re-login that keeps the uuid (`replacing_uuid`), and
        # by a profile switch.
        self._removed_uuids = set()
        #: One sign-in or Local Address save at a time (sign_in.py).
        self.sign_ins = SignInSlot()
        # uuid -> (why the last connect attempt failed, one of the
        # CONNECT_* constants; the ServerId that answered instead and may be
        # tried anyway, or None). The registry answers "is this server
        # connected"; this answers the question the UI has to put to the
        # user, which is what to press. There is no third state: a uuid
        # absent from here has either connected or not been tried, and both
        # mean "nothing to report".
        self._connect_failures = {}
        #: uuid -> is this server on our own network? Filled in when a
        #: connect succeeds, because that is the moment the answer is both
        #: cheap (the name was resolved a moment ago, so it is in the OS
        #: cache) and *true* -- a laptop that moves between home and away
        #: gets a different answer, and it gets it on the connect that the
        #: move forces anyway. Absent means unknown, which the UI falls back
        #: from rather than guesses at.
        self._server_on_lan = {}
        #: uuid -> (token, address) of the locality lookup whose answer we
        #: will accept. Present means one is in flight, which is what keeps
        #: reconnects against a stuck resolver from leaving a thread each;
        #: the token is what lets a slow answer from an older connect
        #: recognise that it has been superseded. See _start_lan_probe.
        self._lan_probe = {}
        self._lan_seq = 0
        # Set on stop(); lets reconnect/retry sleeps end immediately instead
        # of holding shutdown hostage for up to their full backoff interval.
        self._stop_event = threading.Event()
        # The active user's Jellyfin device id / device name. Populated for real
        # from userManager in load_credentials; these placeholders only matter
        # if a connect somehow runs before load. Switching users swaps them so
        # each user presents a distinct device to the servers.
        self.device_id = settings.client_uuid
        self.device_name = settings.player_name
        # Set for the duration of a user switch. The health-check thread and the
        # websocket reconnect loops must stand down while we tear down one
        # user's clients and swap in another's, or a stale tick could resurrect
        # a just-disconnected server under the wrong device id.
        self._switching = threading.Event()
        # Serializes concurrent switch_user calls (e.g. impatient double-click)
        # AND every mutation of self.credentials + its save. The credential
        # list is touched from several worker threads (a finishing login, a
        # switch, remove/update); an unlocked rebind racing an append loses
        # the appended server, and a login finishing mid-switch would file its
        # credential under the wrong user. RLock: switch_user holds it while
        # calling helpers that also take it. Never held across network I/O.
        self._switch_lock = threading.RLock()
        # Bumped by every user switch, and captured by a connect when it
        # reserves its uuid. A connect is mostly time spent inside
        # authenticate(), so it routinely spans a switch -- and neither guard
        # at the publish point could see that: `is_stopping` is about
        # shutdown, and `_removed_uuids` is CLEARED by the switch itself.
        # Comparing the generation is what makes "is this still the user who
        # asked for it" answerable at the moment the answer is needed.
        self._user_generation = 0

        self.health_check = None
        if settings.health_check_interval is not None:
            self.health_check = PeriodicHealthCheck(self.check_all_clients)
            self.health_check.start()

    @staticmethod
    def _get_cli_credential_args():
        from .args import get_args
        a = get_args()
        if a.server and a.username:
            return a.server, a.username, a.password
        return None

    def _find_existing_credential(self, server: str, username: str):
        """Find an existing credential matching the given server and username."""
        if server.endswith("/"):
            server = server[:-1]
        for cred in self.credentials:
            cred_address = cred.get("address", "").rstrip("/")
            cred_username = cred.get("username", "")
            if cred_address == server and cred_username == username:
                return cred
        return None

    @staticmethod
    def _abandon(client):
        """Tear down a client we built and are not going to keep.

        A `JellyfinClient` owns a `requests.Session` from construction, and a
        Quick Connect exchange has been talking over it -- so a refusal that
        simply returns leaks one per attempt, on exactly the paths a user
        retries. Safe on a client that never started anything: the websocket,
        the session and the ping poller each no-op when absent, and
        `client_factory` passes `allow_multiple_clients`, so this cannot reach
        the apiclient's process-wide websocket stop.
        """
        ClientManager._stop_client(client)

    @staticmethod
    def _stop_client(client):
        """Stop an apiclient client; never raises. Every stop goes through here.

        The apiclient's WSClient assigns its KeepAlive before starting it, so a
        stop landing between the two joins an unstarted thread and raises
        RuntimeError (seen from remove_client in a Windows e2e run). The raise
        also skips the rest of the apiclient's stop -- the websocket close,
        the HTTP session, the ping thread -- so it is retried once: the window
        is two adjacent lines, and by then the thread has started and the join
        succeeds. Unguarded, a raise also abandoned every later client in
        stop_all_clients. tests/test_client_stop.py.
        """
        for attempt in (1, 2):
            try:
                client.stop()
                return
            except Exception:
                if attempt == 2:
                    log.warning("could not stop a client cleanly",
                                exc_info=True)
                    return
                log.debug("client stop raised; retrying once", exc_info=True)
                time.sleep(0.05)

    def _update_account(self, server: str, username: str, password: str):
        """Sign a saved account back in from the CLI, keeping its identity.

        **Not remove-then-add**, which is what this was: it deleted the
        credential and saved that *before* trying the password, so a typo
        destroyed a working login -- and a success minted a fresh uuid, the key
        the download catalog's `server_uuid` column and the auto-download
        allow-list are written in. `reauthenticate` is the same gesture done
        properly, and the browser has used it since it existed; this was the
        last site on the old path. CX4.

        Returns ``(signed in, reauthenticate's reason, the route dialled)``. A failure is a log
        line and nothing else: `cli_connect` clears `cli_creds`, so it does
        **not** fall through to adding the server -- the credential it would
        have added is the one already there. The one exception is `add` to a
        server that now answers as another (a reinstall), which signs in to
        it as `add` says to.
        """
        existing = self._find_existing_credential(server, username)
        if existing is None:
            return False, None, None
        # Chosen once: the reinstall fallback dials this same route, and a
        # second choice probes again and can land elsewhere.
        route = self._reauth_address(existing, server)
        uuid, reason = self.reauthenticate(existing["uuid"], username,
                                           password, address=server,
                                           route=route)
        return bool(uuid), reason, route

    def _cli_quick_connect(self, server: str):
        """Run a Quick Connect login from the terminal, printing the code."""

        def show_code(code):
            print(
                _(
                    "Open Jellyfin, go to your user menu -> Quick Connect, "
                    "and enter this code:"
                )
            )
            print("    " + code)
            print(_("Waiting for authorization..."))

        try:
            return self.login_with_quick_connect(server, code_callback=show_code)
        except QuickConnectError as e:
            log.warning(str(e))
            return False

    def cli_connect(self):
        from .args import get_args
        cli_commands = set(get_args().command or [])

        self.accept_server_id = get_args().accept_server
        is_logged_in = self.try_connect()
        add_another = "add" in cli_commands
        clear_accounts = "clear" in cli_commands
        use_quick_connect = get_args().quick_connect
        server_arg = get_args().server

        cli_creds = self._get_cli_credential_args()

        if clear_accounts:
            log.info(_("Clearing all existing accounts."))
            self.remove_all_clients()
            is_logged_in = False

        # Non-interactive Quick Connect: only the server URL is required.
        if use_quick_connect and server_arg:
            cli_creds = None
            if not is_logged_in or add_another or clear_accounts:
                if self._cli_quick_connect(server_arg):
                    log.info(_("Successfully added server."))
                    is_logged_in = True
                else:
                    log.warning(_("Adding server failed."))
                # `add` with a server named means "add this one".
                add_another = False
            else:
                log.warning("--quick-connect --server %s not used: a server "
                            "is already connected. Start with `add` to add "
                            "this one.", server_arg)

        if cli_creds:
            server, username, password = cli_creds
            as_saved = False
            if not clear_accounts:
                existing = self._find_existing_credential(server, username)
                if existing is not None:
                    log.info(_("Account already exists. Updating credentials."))
                    updated, reason, route = self._update_account(
                        server, username, password)
                    if updated:
                        log.info(_("Successfully updated server credentials."))
                        is_logged_in = True
                    elif reason == REAUTH_WRONG_SERVER and add_another:
                        # A reinstall: `add` is what the advice below says
                        # to start with, so it signs in to the new server.
                        log.info("%s now answers as another server than the "
                                 "saved login's; signing in to it.", server)
                        # Where the refused sign-in went.
                        server, as_saved = route, True
                    else:
                        if reason == REAUTH_WRONG_SERVER:
                            log.warning("%s now answers as another server "
                                        "than the saved login's. To sign in "
                                        "to it, start with `add`.", server)
                        log.warning(_("Updating server credentials failed."))
                    if updated or not (reason == REAUTH_WRONG_SERVER
                                       and add_another):
                        cli_creds = None
                        add_another = False

            if cli_creds and (not is_logged_in or add_another or clear_accounts):
                is_logged_in = self.login(server, username, password,
                                          as_saved=as_saved)
                if is_logged_in:
                    log.info(_("Successfully added server."))
                else:
                    log.warning(_("Adding server failed."))
                add_another = False
            elif cli_creds:
                log.warning("--server %s --username %s not used: a server is "
                            "already connected. Start with `add` to add this "
                            "one.", server, username)

        if not is_logged_in or add_another:
            self._cli_prompt(is_logged_in, add_another, use_quick_connect)

    def _cli_prompt(self, is_logged_in, add_another, use_quick_connect):
        """Ask for servers on stdin, if anyone can answer.

        Saved logins that did not connect may only be down: they are left to
        the health check rather than held at a prompt (owner, 2026-12-19).
        Nothing saved and nobody to ask is the one way out, exit 1."""
        saved = bool(self.credentials)
        retrying = ("the saved servers are retried every %s seconds"
                    % settings.health_check_interval
                    if settings.health_check_interval is not None else
                    "nothing retries the saved servers "
                    "(health_check_interval is off)")

        def give_up(why):
            if saved or is_logged_in:
                log.warning("%s; %s.", why, retrying)
                return
            log.error("%s, and no server is saved. Start with --server, "
                      "--username and --password, or --quick-connect "
                      "--server.", why)
            raise SystemExit(1)

        from .args import get_args
        piped = not _stdin_is_terminal()
        if piped and not get_args().read_stdin:
            return give_up("No server to sign in to and no terminal to ask "
                           "on" if not is_logged_in else
                           "`add`: no terminal to ask on")
        if sys.stdin is None:
            # A windowed build: `input` raises RuntimeError, not EOFError.
            return give_up("--read-stdin: this build has no standard input")
        # --read-stdin: answers on a pipe, read as 3.3.0 read them. Nobody is
        # typing, so no deadline and no echo to hide.
        deadline = (not piped and saved and not is_logged_in
                    and not add_another)
        try:
            while not is_logged_in or add_another:
                if deadline:
                    print(_("Server URL: "), end="", flush=True)
                    if not _wait_for_typing(CLI_PROMPT_WAIT_SECS):
                        print()
                        return give_up("No answer in %d seconds"
                                       % CLI_PROMPT_WAIT_SECS)
                    server = input()
                    deadline = False
                else:
                    server = input(_("Server URL: "))
                if use_quick_connect:
                    is_logged_in = self._cli_quick_connect(server)
                else:
                    username = input(_("Username: "))
                    if piped:
                        password = input(_("Password: "))
                    else:
                        try:
                            password = getpass(_("Password: "))
                        except (EOFError, OSError):
                            password = ""

                    is_logged_in = self.login(server, username, password)

                if is_logged_in:
                    log.info(_("Successfully added server."))
                    try:
                        add_another = input(_("Add another server?")
                                            + " [y/N] ")
                    except EOFError:
                        add_another = ""
                    add_another = add_another in ("y", "Y", "yes", "Yes")
                else:
                    log.warning(_("Adding server failed."))
        except EOFError:
            print()
            give_up("No more input")

    def _client_for(self, profile):
        """A client that presents ``profile``'s device, whoever is active.

        A token belongs to an account *and a device*, and a server cancels
        the last one when it issues the next. On the active profile's device,
        a sign-in for another profile signs out the active one."""
        client = self.client_factory()
        user = userManager.get(profile) if profile else None
        if user is not None:
            client.config.app(USER_APP_NAME, CLIENT_VERSION,
                              userManager.device_name_for(user),
                              user["device_id"])
        return client

    def client_factory(self):
        client = JellyfinClient(allow_multiple_clients=True)
        client.config.data["app.default"] = True
        client.config.app(
            USER_APP_NAME, CLIENT_VERSION, self.device_name, self.device_id
        )
        client.config.data["http.user_agent"] = USER_AGENT
        client.config.data["auth.ssl"] = not settings.ignore_ssl_cert
        client.config.data["auth.tls_server_ca"] = settings.tls_server_ca

        if settings.tls_client_cert:
            client.config.data["auth.tls_client_cert"] = settings.tls_client_cert
            client.config.data["auth.tls_client_key"] = settings.tls_client_key
            client.auth.create_session_with_client_auth()

        return client

    def credential_client(self, server_id, user_id):
        """A client for one person built from their saved credential alone.

        D2 (ruled 2026-09-26): a download queued by a profile that is not
        active is fetched with THAT profile's saved credential. So this looks
        in every profile, not just the active one, for a login whose server
        and account are exactly this pair, and brings up an HTTP session with
        its token -- no websocket and no posted capabilities (Izzie: "it
        doesn't need a websocket connection or posted session capabilities,
        just a credential"). It is not registered in `self.clients`, so
        nothing else in the app sees it or speaks through it.

        A login with spare tokens, or more than one address to try, is signed
        in over them like a connect. If none of them takes it, the client for
        the first is handed back all the same, if its server says who it is:
        its requests then fail the way the caller handles, a refused token
        included.

        Returns ``(uuid, client)``, and the caller owns the client and must
        `stop()` it. ``(uuid, None)`` is "not now": there is a login, and
        nothing answers at its address, or another server does. None is
        "no such login", which the caller lists as waiting for a sign-in.
        """
        from .users import userManager
        not_now = None
        for user in list(userManager.users):
            for cred in (user.get("credentials") or ()):
                if (cred.get("Id"), cred.get("UserId")) != (server_id,
                                                            user_id):
                    continue
                token = cred.get("AccessToken")
                routes = routes_for(cred, self._probe_server_id,
                                    on_lan=resolved_host_is_private)
                address = routes[0] if routes else None
                if not (token and address):
                    continue
                if len(routes) > 1 or cred.get("_alt_tokens"):
                    login = dict(cred)
                    client, failed, repaired, _tried = \
                        self._authenticate_routes(login, routes, user["id"])
                    if client is not None:
                        if repaired:
                            self._keep_token(user["id"], cred["uuid"], token,
                                             login["AccessToken"])
                        client.start(websocket=False)
                        return cred.get("uuid"), client
                    self._abandon(failed)
                client = self._client_for(user["id"])
                if not self._may_have_token(cred, address, client):
                    self._abandon(client)
                    not_now = not_now or (cred.get("uuid"), None)
                    continue
                client.config.auth(address, user_id, token,
                                   not settings.ignore_ssl_cert)
                client.logged_in = True
                client.start(websocket=False)
                return cred.get("uuid"), client
        return not_now

    def _connect_all(self):
        is_logged_in = False

        local_ips = get_local_ips()

        def connection_priority(server):
            host = extract_host(server["address"])

            # Highest priority: same subnet as us
            if is_ipv4(host) and is_local_subnet(host, local_ips):
                return 0

            # Second priority: other private IPs (maybe reachable via VPN, etc.)
            if is_ipv4(host):
                try:
                    if ipaddress.IPv4Address(host).is_private:
                        return 1
                except ipaddress.AddressValueError:
                    pass

            # Lowest priority: hostnames / external addresses
            return 2

        # Sort creds list by local-first priority
        sorted_credentials = sorted(self.credentials, key=connection_priority)

        # Group by server Id, preserving the priority order within each group.
        # Different servers connect CONCURRENTLY; the addresses for one server
        # stay a serial fallback chain, because the sort put the most local
        # address first and racing them would let a worse route win.
        chains = OrderedDict()
        for server in sorted_credentials:
            chains.setdefault(server["Id"], []).append(server)
        chains = list(chains.values())
        if not chains:
            return False

        # The server the UI wants to open on. If it comes up we can render
        # immediately and let the rest arrive behind the homepage; only if it
        # is unreachable do we wait for the others.
        prefer_uuid = None
        try:
            prefer_uuid = userManager.get_last_server()
        except Exception:
            log.debug("Could not read the remembered server.", exc_info=True)
        # None = no preference, in which case the FIRST server to answer
        # releases the UI. Defaulting to chain 0 instead would have recreated
        # the original problem for anyone who has not switched servers yet:
        # if chain 0 is the dead one, we would wait out its timeout again.
        preferred = None
        if prefer_uuid:
            for index, chain in enumerate(chains):
                if any(s.get("uuid") == prefer_uuid for s in chain):
                    preferred = index
                    break

        ready = threading.Event()      # UI may render
        done = threading.Event()       # every chain has finished
        state = {"connected": 0, "finished": 0}
        lock = threading.Lock()

        def run(index, chain):
            ok = False
            try:
                for server in chain:
                    if self.is_stopping:
                        break
                    if self.connect_client(server):
                        ok = True
                        break
            except Exception:
                log.error("Connecting to server failed.", exc_info=True)
            with lock:
                if ok:
                    state["connected"] += 1
                state["finished"] += 1
                all_done = state["finished"] == len(chains)
                # Late = the UI has already rendered without this server, so
                # it has to be told to pick it up.
                late = ok and ready.is_set()
                # With a remembered server we hold for that one specifically,
                # so the library does not open on whichever server happened to
                # answer first and then jump when the right one arrives.
                # Without one, any success will do.
                release = ok if preferred is None else (ok and index == preferred)
                if release or all_done:
                    ready.set()
                if all_done:
                    done.set()
            if late:
                try:
                    self.on_server_connected()
                except Exception:
                    log.debug("Late-connect notification failed.",
                              exc_info=True)

        threads = []
        for index, chain in enumerate(chains):
            # Daemon: connect_all returns as soon as the UI can render, so
            # these outlive it, and a server stuck in authenticate's timeout
            # must never hold up process exit.
            thread = threading.Thread(
                target=run, args=(index, chain), daemon=True,
                name="connect-%d" % index)
            threads.append(thread)
            thread.start()

        # Unblocks on the preferred server connecting, or on every chain
        # finishing. Waiting for ALL of them was the old behaviour by
        # accident: authenticate carries a 10s+ timeout, so one server being
        # down delayed the library by that much before anything rendered.
        ready.wait()
        with lock:
            is_logged_in = state["connected"] > 0
            pending = len(chains) - state["finished"]
        if pending > 0:
            log.info("Rendering with the preferred server; %d still connecting.",
                     pending)
        return is_logged_in

    def load_credentials(self):
        """Load the active user's saved credentials. Fast (no network) — call
        this before connecting so callers know which servers exist up front.

        userManager owns persistence now (users.json); on first run it migrates
        the legacy cred.json into a "(default)" user. We adopt that user's
        device id / name so its servers see the right device."""
        userManager.load()
        self._adopt_active_user()

    def _adopt_active_user(self):
        """Point our live credential list + device identity at the active user."""
        self.credentials = userManager.credentials_for_active()
        self.device_id = userManager.active_device_id
        self.device_name = userManager.active_device_name

    def connect_all(self):
        """Connect to all loaded credentials (call load_credentials first),
        honouring connect_retry_mins. Returns whether any server connected."""
        is_logged_in = self._connect_all()
        if settings.connect_retry_mins and not is_logged_in:
            log.warning(
                "Connection failed. Will retry for {0} minutes.".format(
                    settings.connect_retry_mins
                )
            )
            for attempt in range(settings.connect_retry_mins * 2):
                if self._stop_event.wait(30):
                    break
                is_logged_in = self._connect_all()
                if is_logged_in:
                    break

        return is_logged_in

    def try_connect(self):
        self.load_credentials()
        return self.connect_all()

    def save_credentials(self, waking=None, forget_dormant=False):
        # Persist into the active user's record in users.json. Strip volatile
        # runtime keys first (a stale "connected: true" is misleading on reload).
        # Returns whether the file was written.
        return userManager.set_active_credentials(
            clean_credentials_for_save(self.credentials), waking=waking,
            forget_dormant=forget_dormant,
        )

    @staticmethod
    def _normalize_server(server: str) -> str:
        if server.endswith("/"):
            server = server[:-1]

        protocol, ipv6_host, ipv4_host, port, path = path_regex.match(server).groups()

        if not protocol:
            log.warning("Adding http:// because it was not provided.")
            protocol = "http://"

        if protocol == "http://" and not port:
            log.warning("Adding port 8096 for insecure local http connection.")
            log.warning(
                "If you want to connect to standard http port 80, use :80 in the url."
            )
            port = ":8096"

        return "".join(filter(bool, (protocol, ipv6_host, ipv4_host, port, path)))

    @staticmethod
    def _answering_server(client):
        """The server dict a connect has just filled in, or ``{}``.

        ``connect_to_address`` fetches ``/System/Info/Public`` and writes
        ``Id``, ``Name`` and ``Version`` into the credential store, so which
        server is on the other end is known before any password or Quick
        Connect code is exchanged. The same dict ``_finalize_login`` reads
        later, which is what keeps the early and late checks comparing the
        same thing.
        """
        return answering_server(client)

    @staticmethod
    def _replaces_the_same_server(replacing_uuid, server, credentials):
        """Whether re-authenticating ``replacing_uuid`` reached the server
        that uuid already stands for.

        The re-auth form lets the address be edited -- deliberately, because
        a server that moved is what it is for -- so the answer can come from
        a different server entirely. The uuid is what the download catalog's
        ``server_uuid`` column and the auto-download allow-list are written
        in, and what ``UserManager.server_id_for`` resolves to the catalog's
        content scope. The rows themselves are scoped by their own content
        server, so they would not move ("Try Anyway" does change the server
        behind a uuid, `connect_client`); but a password typed for another
        server is a new login, not this one signed in again.

        One rule, one function, three application points, and the ranking
        between them matters. The call inside ``_finalize_login`` is the
        **authority**: it is the one holding the switch lock, the one that
        knows which user the credential is being filed under, and the one
        standing between the answer and the write. Searching the *active*
        user's list there is what refused legitimate re-auths and got the
        first attempt reverted, because a login that outlived a user switch
        is filed under its initiator.

        The two calls in the re-auth entry points run earlier, against the
        credential those already looked up, and exist for what happens
        before the write rather than to protect it: they keep a password or
        a Quick Connect approval from being spent on a server that is about
        to be refused, and they are where the refusal can say *why*.

        Says yes whenever it cannot prove otherwise -- the credential is
        gone, or either side records no ``Id``. Refusing there would lock a
        user out of a server with no way back except remove-and-re-add,
        which mints a fresh uuid: the loss this whole path exists to
        prevent. The replacement writes the ``Id``, so a credential saved
        before it was kept becomes checkable after one re-auth.
        """
        prior = next((c for c in credentials or ()
                      if c.get("uuid") == replacing_uuid), None)
        if prior is None:
            return True
        old_id, new_id = prior.get("Id"), server.get("Id")
        if not old_id or not new_id or old_id == new_id:
            return True
        log.error(
            "Refusing to sign back in to %s: that address answered as server "
            "%s, not %s. Add it as a new server instead.",
            replacing_uuid, new_id, old_id)
        return False

    def begin_sign_in(self, owner_id=None, server="", username="",
                      waiting=False):
        """Take the one sign-in slot. Returns the `Attempt` to hand to the
        entrance, or None while another sign-in is in progress.

        ``owner_id``: the profile it is for, when that is not the active one
        -- an add made while a profile switch is in flight belongs to the
        profile that was on screen (Izzie, 2026-09-28). ``waiting``: a Quick
        Connect, which does not hold the slot until it is approved."""
        attempt = Attempt(profile=owner_id or userManager.active_id,
                          server=server, username=username)
        return self.sign_ins.begin(attempt, waiting=waiting)

    def _begin_own(self, **kw):
        """For the entrances the command line calls, with no form holding the
        slot for them."""
        attempt = self.begin_sign_in(**kw)
        if attempt is None:
            log.warning(_("Another sign-in is still in progress."))
        return attempt

    def _logins_of(self, profile):
        """One profile's saved logins: the live list for the active one, a
        copy for any other. The caller holds `_switch_lock`, which is what
        keeps "active" meaning one thing."""
        if profile is None or profile == userManager.active_id:
            return self.credentials
        return userManager.credentials_of(profile)

    def _saved_login(self, profile, uuid):
        with self._switch_lock:
            return next((c for c in self._logins_of(profile)
                         if c.get("uuid") == uuid), None)

    @staticmethod
    def _account_in(logins, server):
        """The login in ``logins`` for the account ``server`` signed in to."""
        if not (server.get("Id") and server.get("UserId")):
            return None
        return next((c for c in logins
                     if c.get("Id") == server["Id"]
                     and c.get("UserId") == server["UserId"]), None)

    def _finalize_login(
        self, client: "JellyfinClient", username: str, attempt,
        dialled=None, replacing_uuid=None,
    ):
        """Write a sign-in the server has accepted. Returns the uuid of the
        login it went to, or False.

        The client must already hold a valid AccessToken for its first server
        (either from a password login or a Quick Connect exchange).
        ``attempt`` says which profile it is for -- not whoever is active by
        now -- and whether it still counts. ``dialled`` is the address we
        connected to, which is not always the one the apiclient reports: it
        drops a default port and follows redirects.

        ``replacing_uuid`` re-authenticates a server that is already saved: the
        new token replaces the old credential *in place*, under the identity
        the rest of the app has written down (see ``reauthenticate``). Shared
        with the add-a-server path rather than written beside it, because
        everything else this does -- the user-switch handover, the removed-uuid
        interaction, tearing the client down again if a switch slipped in --
        applies identically and is not obvious from either call site.
        """
        server = client.auth.credentials.get_credentials()["Servers"][0]
        profile = attempt.profile
        # Network work before the switch lock: the server's own idea of its
        # LAN address, kept only if it answers as this server (#873 -- a
        # container reports the port inside it, which answers nothing here).
        prefill = (None if attempt.reason
                   else self._local_address_offer(client, server))
        server["username"] = username
        with self._switch_lock:
            # Did the user switch while we were logging in? Then this is
            # filed under whoever started it, and never connected here.
            handed_off = (profile is not None
                          and profile != userManager.active_id)
            logins = self._logins_of(profile)
            if replacing_uuid and not self._replaces_the_same_server(
                    replacing_uuid, server, logins):
                return False
            asked_for = next((c for c in logins
                              if c.get("uuid") == replacing_uuid), None)
            prior = asked_for
            if asked_for is not None and self._another_person(asked_for,
                                                              server):
                # Replaced below, as on every other sign-in path.
                prior = replacing_uuid = None
            if prior is None and not replacing_uuid:
                # #873: the same account at another address is the same
                # login. A second credential meant a second token on one
                # device id, and the server revokes the first when it
                # issues the second.
                prior = self._account_in(logins, server)
            woken = None
            if prior is None and not replacing_uuid:
                # Signing in as a person whose login was set aside wakes it,
                # with its uuid (`users._set_aside_dormant`).
                woken = prior = userManager.find_dormant(
                    profile if profile is not None else userManager.active_id,
                    server.get("Id"), server.get("UserId"))
            # A credential uuid names exactly one profile and one login, so a
            # new login always gets a fresh one.
            server["uuid"] = (prior["uuid"] if prior is not None
                              else replacing_uuid or str(uuid.uuid4()))
            # Owner, 2026-12-19: one login per server on a profile, so
            # another person's replaces it. Not a twin merge: their
            # downloads and unsent marks stay theirs, by (ServerId, UserId).
            replaced = [c["uuid"] for c in logins
                        if c.get("Id") == server.get("Id")
                        and c.get("uuid") != server["uuid"]
                        and self._another_person(c, server)]
            # ...except that waking a set-aside login swaps (owner,
            # 2026-12-20): the one it replaces is set aside, not deleted.
            waking = ((woken["uuid"], clean_credentials_for_save(
                [c for c in logins if c.get("uuid") in replaced]))
                if woken is not None else None)
            self._carry_routes(server, dialled, prior, asked_for, prefill)
            given_up = not self.sign_ins.commit(attempt)
            if given_up:
                # Given up on, and accepted anyway. Nothing of it is added,
                # but the server cancelled this account's saved token when it
                # issued this one, if the two addresses are one live server
                # (docs/do-not-fix.md F69). It is the newest: the slot has
                # been held since before it was asked for.
                saved = self._account_in(logins, server)
                kept = (saved["uuid"] if saved is not None
                        and self._keep_token(
                            profile, saved["uuid"], saved.get("AccessToken"),
                            server["AccessToken"]) else None)
            else:
                if handed_off:
                    # It connects the next time that profile is active.
                    log.warning(
                        "Login finished after a user switch; filing the "
                        "server under the original user.")
                    filed = userManager.append_credentials_for(
                        profile, clean_credentials_for_save([server])[0],
                        dropping=replaced, waking=waking)
                    if filed and woken is not None:
                        log.info("Signed in as a set-aside account; set "
                                 "aside login %s of that profile.",
                                 ", ".join(replaced) or "none")
                    elif filed and replaced:
                        log.info("Signed in as another account; removed "
                                 "login %s of that profile.",
                                 ", ".join(replaced))
                    return server["uuid"] if filed else False
                # An explicit login supersedes any earlier removal of this
                # uuid, which a re-authentication keeps.
                with self._client_lock:
                    self._removed_uuids.discard(server["uuid"])
                    for gone in replaced:
                        self._removed_uuids.add(gone)
                        self._forget_server_state(gone)
                if woken is not None:
                    log.info("Signed in as a set-aside account; set aside "
                             "login %s.", ", ".join(replaced) or "none")
                elif replaced:
                    log.info("Signed in as another account; removed "
                             "login %s.", ", ".join(replaced))
                if replaced:
                    self.credentials = [c for c in self.credentials
                                        if c.get("uuid") not in replaced]
                # In place, keeping the list position: the Servers tab draws
                # in this order and a re-auth is not a reordering. Appending
                # instead left TWO credentials under one uuid -- and the
                # duplicate is invisible in the switcher, which keys by uuid,
                # while every save writes both and every connect races them.
                for index, cred in enumerate(self.credentials):
                    if cred.get("uuid") == server["uuid"]:
                        self.credentials[index] = server
                        break
                else:
                    self.credentials.append(server)
                self.save_credentials(waking=waking)
        # The connect below can take a while and must not hold the form.
        self.sign_ins.finish(attempt)
        if given_up:
            # Nothing happens here if its profile is not the active one.
            if kept and self._reconnect(kept):
                self.on_server_connected()
            return False
        if not handed_off:
            for gone in replaced:
                self._disconnect_client(uuid=gone)
        # Offline mode too: signing in is asking for the server, and the form
        # has nothing to land on without it. The form rebuilds the source.
        self._reconnect(server["uuid"], offline_too=True)
        return server["uuid"]

    @staticmethod
    def _another_person(saved, server):
        """A saved login with no `UserId` is nobody else: the apiclient blanks
        it together with a refused token, and v3.3.0 could save that. Taking
        it for another person would leave that login's downloads behind."""
        return bool(saved.get("UserId") and server.get("UserId")
                    and saved["UserId"] != server["UserId"])

    @staticmethod
    def _carry_routes(server, dialled, prior, asked_for, prefill):
        """Settle ``server``'s two addresses and its consent.

        A sign-in replaces the whole dict, and the routes are the user's, not
        the server's. ``prior`` is the login being written over, ``asked_for``
        the one the form was about; they differ when somebody else signed in
        on that form.

        **Signing in over an unencrypted home address is the consent for it**
        (owner, 2026-12-13), also after an earlier no: the user signed in by
        that address, and without it the new login had no way to connect.
        Where the server says it is counts as well, for one that moves the
        path, but not if what was typed is https."""
        used = [dialled]
        if not (dialled or "").lower().startswith("https:"):
            used.append(server.get("address"))
        home = next((c for c in (prior, asked_for) if c is not None
                     and same_address(dialled, c.get("local_address"))), None)
        if home is not None:
            # Signed in over the home address: that says nothing about the
            # other one, which is still the address.
            server["address"] = home.get("address")
            server["local_address"] = home["local_address"]
        elif prior is not None and prior is not asked_for:
            server["address"], server["local_address"] = merge_addresses(
                prior.get("address"), prior.get("local_address"),
                server.get("address"))
        elif prior is not None:
            server["local_address"] = prior.get("local_address")
        if prior is not None and "allow_insecure_local" in prior:
            server["allow_insecure_local"] = prior["allow_insecure_local"]
        # None is "never set". The user clearing it saves "", which stays.
        if (server.get("local_address") is None and prefill
                and not same_address(prefill, server.get("address"))):
            server["local_address"] = prefill
        if needs_consent(server) and any(
                same_address(a, server["local_address"]) for a in used):
            server["allow_insecure_local"] = True

    def _keep_token(self, profile, uuid, old, token):
        """Save ``token`` as the one that works for a login of ``profile``,
        in place of ``old`` and its spares. Returns False, changing nothing,
        if the login is gone or has had another token since."""
        with self._switch_lock:
            login = next((c for c in self._logins_of(profile)
                          if c.get("uuid") == uuid), None)
            if login is None or login.get("AccessToken") != old:
                return False
            login["AccessToken"] = token
            login.pop("_alt_tokens", None)
            self._save_login_of(profile, login)
            return True

    def _save_login_of(self, profile, login):
        """Save a change to one of `_logins_of` ``profile``. The caller still
        holds `_switch_lock`."""
        if profile is None or profile == userManager.active_id:
            self.save_credentials()
        else:
            userManager.append_credentials_for(profile, login)

    def login(self, server: str, username: str, password: str, attempt=None,
              as_saved=False):
        """Add a server under a **new** identity. `reauthenticate` is the one
        that signs back in to a server already saved, keeping its uuid.
        ``as_saved``: ``server`` is a saved route, dialled as it is
        (`_reauth_address`). Returns the login's uuid, or False."""
        attempt = attempt or self._begin_own(server=server, username=username)
        if attempt is None:
            return False
        client = None
        try:
            if not as_saved:
                server = self._normalize_server(server)
            client = self._client_for(attempt.profile)
            client.auth.connect_to_address(server)
            if not self.sign_ins.sending(attempt):
                return False
            result = client.auth.login(server, username, password)
            if "AccessToken" not in result:
                return False
            return self._finalize_login(client, username, attempt,
                                        dialled=server)
        finally:
            self.sign_ins.finish(attempt)
            # Spent either way: this client only ever carried the token as far
            # as the credential store, and the one that goes in the registry is
            # built by `connect_client`. CR11.
            if client is not None:
                self._abandon(client)

    def quick_connect_initiate(self, server: str, profile=None):
        """Start a Quick Connect request against ``server``.

        Returns ``(client, secret, code)``. The ``code`` must be shown to the
        user to enter in their (already authenticated) Jellyfin session.
        Raises QuickConnectError if the server is unreachable or has Quick
        Connect disabled.
        """
        client = self._client_for(profile)
        try:
            client.auth.connect_to_address(server)
            servers = client.auth.credentials.get_credentials().get("Servers")
            if not servers:
                raise QuickConnectError(_("Could not connect to the server."))
            address = servers[0]["address"]
            session = client.auth.session

            if not client.auth.API.quick_connect_enabled(address, session):
                raise QuickConnectError(
                    _("Quick Connect is not enabled on this server."))

            data = client.auth.API.quick_connect_initiate(address, session)
            if not data:
                raise QuickConnectError(_("Could not start Quick Connect."))
        except Exception:
            # The caller never sees this client -- the refusal is an exception
            # -- so nobody else can tear it down. CR11.
            self._abandon(client)
            raise

        return client, data["Secret"], data["Code"]

    def quick_connect_wait(self, client, secret: str, attempt,
                           replacing_uuid=None, dialled=None):
        """Poll until the Quick Connect request is authorized, then log in.

        Returns the login's uuid, or False on timeout/cancellation/failure.
        Cancelling is ``sign_ins.cancel(attempt)``; another sign-in starting
        ends it the same way. ``replacing_uuid`` re-authenticates a server
        already saved under that identity rather than adding a new one -- see
        ``_finalize_login``.

        **Takes ownership of ``client``** (and of the attempt): it is torn
        down here whatever happens, because the credential is what the caller
        wanted and the registry's client is built by `connect_client`. A wait
        the user walked away from ran for up to five minutes on that session.
        CR11.
        """
        try:
            return self._quick_connect_wait(client, secret, attempt,
                                            replacing_uuid, dialled)
        finally:
            self.sign_ins.finish(attempt)
            self._abandon(client)

    def _quick_connect_wait(self, client, secret, attempt, replacing_uuid,
                            dialled):
        address = client.auth.credentials.get_credentials()["Servers"][0]["address"]
        session = client.auth.session

        deadline = time.time() + QUICK_CONNECT_TIMEOUT_SECS
        authorized = False
        while time.time() < deadline:
            if attempt.reason is not None:
                return False
            state = client.auth.API.quick_connect_state(address, secret, session)
            if state.get("Authenticated"):
                authorized = True
                break
            time.sleep(QUICK_CONNECT_POLL_SECS)

        if not authorized:
            log.warning("Quick Connect timed out waiting for authorization.")
            return False
        if not (self.sign_ins.approve(attempt)
                and self.sign_ins.sending(attempt)):
            return False

        result = client.auth.login_with_quick_connect(address, secret)
        if "AccessToken" not in result:
            log.warning("Quick Connect authentication failed.")
            return False

        return self._finalize_login(client, result["User"]["Name"], attempt,
                                    dialled=dialled or address,
                                    replacing_uuid=replacing_uuid)

    def login_with_quick_connect(self, server: str, code_callback=None,
                                 attempt=None):
        """High-level Quick Connect login.

        Initiates the request, hands the user-facing code to ``code_callback``,
        then blocks polling until authorized. Raises QuickConnectError on setup
        failure; returns the login's uuid or False from the wait phase.
        """
        attempt = attempt or self._begin_own(server=server, waiting=True)
        if attempt is None:
            return False
        try:
            server = self._normalize_server(server)
            client, secret, code = self.quick_connect_initiate(
                server, attempt.profile)
            try:
                if code_callback is not None:
                    code_callback(code)
            except Exception:
                # `quick_connect_wait` owns the tear-down, and we are not
                # going to reach it. CR11.
                self._abandon(client)
                raise
            return self.quick_connect_wait(client, secret, attempt,
                                           dialled=server)
        finally:
            self.sign_ins.finish(attempt)

    def validate_client(self, client: "JellyfinClient", dry_run=False, server=None):
        # Retries and timeout are bounded for this specific call: the default
        # 30s × 5 retries can wedge the health-check thread for ~2.5 minutes if
        # the server is unresponsive. Still ~80 s under a stall -- the session
        # adapter's own urllib3 retries (http.max_retries) multiply it -- so
        # nothing may wait on this thread unbounded. On exception, fall
        # through to the "not in client list" branch below to force a
        # reconnect (a timeout is a broken connection).
        try:
            client_list = client.jellyfin.sessions(timeout=10, retry=1)
        except Exception:
            log.warning("Health check session query failed; treating as disconnected.", exc_info=True)
            client_list = []

        if client_list is None:
            log.warning(
                "Client check failed, proceeding anyways. (Client list is unset.)"
            )
            return True

        for f_client in client_list:
            if f_client.get("DeviceId") == self.device_id:
                break
        else:
            if not dry_run:
                log.warning(
                    "Client is not actually connected. (It does not show in the client list.)"
                )
                # Silence the client's own callbacks so stopping it can't fire
                # the websocket reconnect loop on top of us, then drop it from
                # the registry — check_all_clients' credential pass (or the
                # next health-check tick) reconnects it cleanly.
                client.callback = lambda *_: None
                client.callback_ws = lambda *_: None
                removed = server is not None and self._disconnect_client(
                    server=server, expected_client=client
                )
                if not removed:
                    # Not (or no longer) the registered client for this
                    # server — a reconnect may have replaced it while we were
                    # probing. Stop our stale handle and leave the registry
                    # alone.
                    self._stop_client(client)
            return False

        return True

    def setup_client(self, client: "JellyfinClient", server, do_retries=True):
        # The apiclient's WSClient redials in a tight loop with NO delay while
        # the server is unreachable — a refused connect returns instantly, so
        # a down server gets hammered with tens of thousands of attempts. Its
        # on_error callback runs on that same redial thread, so blocking here
        # (interruptibly) is the backoff. Reset ONLY on WebSocketConnect: it
        # runs on the same WS thread (no cross-thread write to the cell), and
        # HTTP-layer failure events ("ServerUnreachable") arrive through this
        # same closure from other threads mid-outage — resetting on those
        # would both race the generator and keep restarting the backoff at 1s.
        ws_error_backoff = [None]

        def event(event_name, data):
            if event_name == "WebSocketError":
                gen = ws_error_backoff[0]
                if gen is None:
                    gen = ws_error_backoff[0] = expo(60)
                self._stop_event.wait(next(gen))
                self.callback(client, event_name, data)
                return

            if event_name == "WebSocketDisconnect":
                timeout_gen = expo(100)
                # Identity check, not membership: a stale WSClient thread
                # (e.g. parked in the error backoff above while its client was
                # replaced) fires a final WebSocketDisconnect on exit; acting
                # on it would tear down the healthy replacement.
                if self.clients.get(server["uuid"]) is client:
                    while not self.is_stopping and not settings.work_offline:
                        timeout = next(timeout_gen)
                        log.info(
                            "No connection to server. Next try in {0} second(s)".format(
                                timeout
                            )
                        )
                        self._disconnect_client(server=server,
                                                expected_client=client)
                        # Interruptible: this runs on a non-daemon websocket
                        # thread, and an uninterruptible sleep here used to
                        # hold app exit hostage for up to the full backoff.
                        if self._stop_event.wait(timeout):
                            break
                        if self.connect_client(server, False):
                            self.on_server_connected()
                            break
            elif event_name == "WebSocketConnect":
                ws_error_backoff[0] = None  # same WS thread as the errors
                log.info("WebSocket connected, posting capabilities")
                # API might not be ready yet. retry a few times.
                for i in range(6):
                    if self.is_stopping:
                        break
                    try:
                        client.jellyfin.post_capabilities(CAPABILITIES)
                        break
                    except Exception:
                        if i == 5:
                            log.warning(
                                "Failed to post capabilities on connect",
                                exc_info=True,
                            )
                        else:
                            time.sleep(2)
                self.callback(client, event_name, data)
            else:
                self.callback(client, event_name, data)

        client.callback = event
        client.callback_ws = event
        client.start(websocket=True)

        # The "is this device actually connected" test (does it appear in the
        # server's Sessions list?) only governs whether we're a usable cast /
        # remote-control target — browsing and direct playback work as soon as
        # we hold a valid token. That check blocks for ~3s+ (and longer when it
        # retries on a "halfway connected" client), so don't hold up the UI on
        # it: verify in the background. Only a top-level connect (do_retries)
        # owns the verifier; rebuilds it spawns are validated inline by it.
        if do_retries:
            threading.Thread(target=self._verify_connected, args=(client, server),
                             name="verify-connected", daemon=True).start()

    def _verify_connected(self, client, server):
        """Background confirmation that the websocket session registered with
        the server (needed only for cast / remote control; browsing already
        works via the token). On a confirmed "halfway connected" client — one
        that never shows up in the server's session list — rebuild it with
        bounded retries, the same remedy the startup path used to run
        synchronously, now off the UI's critical path."""
        if self._is_session_live(client, server):
            self._mark_cast_ready(server)
            return

        # Jellyfin client sometimes "connects" halfway but doesn't actually
        # work. Retry a few times to reduce the odds of this happening.
        partial_reconnect_attempts = 3
        for i in range(partial_reconnect_attempts):
            if self.is_stopping:
                return
            log.warning(
                f"Partially connected. Retrying {i+1}/{partial_reconnect_attempts}."
            )
            self._disconnect_client(server=server)
            if self._stop_event.wait(1):
                return
            # do_retries=False: no nested verifier — we confirm it ourselves.
            if not self.connect_client(server, False):
                continue
            if self._is_session_live(self.clients.get(server["uuid"]), server):
                self._mark_cast_ready(server)
                return
        # Gave up on the fast retries: reflect the degraded state now, then
        # keep trying with bounded backoff. A flaky server (e.g. one that
        # blackholes rather than refuses) routinely needs longer than the
        # three quick attempts, and without this the server stays dropped
        # until the next health-check tick — or forever if health checks are
        # disabled.
        self.on_servers_changed()
        backoff = expo(60)
        deadline = time.time() + VERIFY_RETRY_WINDOW_SECS
        while time.time() < deadline:
            if self._stop_event.wait(next(backoff)):
                return
            if settings.work_offline or self._switching.is_set():
                return
            with self._client_lock:
                if server["uuid"] in self._removed_uuids:
                    return  # the user removed this server; stop retrying it
            if self._server_is_connected(server):
                return  # a health tick or ws redial reconnected it already
            if self.connect_client(server, False):
                # Browsable again (the token works). Confirm the cast session
                # with a single dry probe; if it still isn't registered, keep
                # the connection rather than churning through more rebuilds.
                client = self.clients.get(server["uuid"])
                if client is not None and self.validate_client(client, dry_run=True):
                    self._mark_cast_ready(server)
                else:
                    self.on_servers_changed()
                self.on_server_connected()
                return
        self.on_servers_changed()

    def _mark_cast_ready(self, server):
        if not server.get("cast_ready"):
            server["cast_ready"] = True
            self.on_servers_changed()

    def _is_session_live(self, client, server=None):
        """True once this device shows in the server's session list. Probes
        once, then once more after a short delay (the session can take a moment
        to register after the websocket connects). The second probe is
        non-dry-run: pass the server dict so a failed client is removed from
        the registry (identity-checked), not just stopped in place."""
        if client is None:
            return False
        if self.validate_client(client, True):
            return True
        log.info("Not connected yet, waiting 3 seconds...")
        if self._stop_event.wait(3):
            return False
        if self.validate_client(client, server=server):
            log.info("Actually connected now.")
            return True
        return False

    def remove_client(self, uuid: str):
        with self._client_lock:
            self._removed_uuids.add(uuid)
            self._forget_server_state(uuid)
        with self._switch_lock:
            gone = [s for s in self.credentials if s["uuid"] == uuid]
            self.credentials = [
                server for server in self.credentials if server["uuid"] != uuid
            ]
            # A login set aside on that server holds a live token, and is
            # deleted with it (owner, 2026-12-20).
            self.save_credentials(forget_dormant=(gone[0].get("Id") or False)
                                  if gone else False)
        self._disconnect_client(uuid=uuid)

    def _forget_server_state(self, uuid=None):
        """Drop the per-uuid answers about a server: why its last connect
        failed, whether it is on this network, and any locality lookup in
        flight. With `uuid`, that one server; without, all of them.

        One place because the three have one lifetime -- they are answers
        *about a credential*, and the Servers tab reads all three in the window
        between a credential list changing and the next connect landing. One of
        them surviving that is the tab saying something untrue about a server
        nothing has tried: "Signed out", with Sign In Again emphasised, or the
        wrong home/away icon. CR9.

        A removed-and-re-added server does get a fresh uuid, which would hide
        the first of those -- but that is a property of `_finalize_login` and
        not one to depend on from here, and it does nothing for the profile
        switch, where the uuids come back.

        The caller holds `_client_lock`.
        """
        if uuid is None:
            self._connect_failures.clear()
            self._server_on_lan.clear()
            self._lan_probe.clear()
            return
        self._connect_failures.pop(uuid, None)
        self._server_on_lan.pop(uuid, None)
        self._lan_probe.pop(uuid, None)

    def _record_connect_failure(self, uuid, client, server, tried,
                                refused=None):
        """Work out *why* a connect failed, and remember it for the UI.

        The apiclient cannot be asked. `connect_to_server` answers
        `Unavailable` both when the address does not respond and when it
        responds and refuses our token -- the revoked-token branch
        (`validate_authentication_token` returning nothing) falls into the
        same return as a socket error. So the two are told apart here, by
        asking the one endpoint that needs no credential: if the server
        answers `/System/Info/Public`, it is up, and what it rejected was
        the saved login. At any of the routes ``tried``: away from home, or
        behind a router that does not hairpin, only one of them does.

        Unauthenticated and on the apiclient's own session, so this adds no
        request path of its own and no place for a token to leak into
        (`docs/auth-headers.md`).

        ``refused`` is the other server that has just been tried anyway and
        turned the login down: it is not offered again. Returns the id of
        another server that answered, or None.
        """
        reason, changed = CONNECT_UNREACHABLE, None
        for route in tried:
            # No answer means we could not establish that the server is up,
            # which is exactly what "unreachable" claims. Wrong in the
            # direction that offers Retry rather than demanding a password
            # the user may not need to type.
            found = self._server_at(client, route)
            if not found:
                continue
            if not server.get("Id") or found == server["Id"]:
                reason, changed = CONNECT_SIGNED_OUT, None
                break
            # Also the one that has just ``refused``: signing in there again
            # is refused too (`_replaces_the_same_server`).
            reason, changed = CONNECT_WRONG_SERVER, found
        with self._client_lock:
            self._connect_failures[uuid] = (
                reason, None if changed == refused else changed)
        log.info("Server %s did not connect (%s).",
                 server.get("Name") or server.get("address"), reason)
        if changed and changed == refused:
            log.warning("Server %s does not know the saved login (a new "
                        "installation). To sign in to it, start with `add`.",
                        changed)
        elif changed and changed != self.accept_server_id:
            log.warning("If you reinstalled the server: in command-line "
                        "mode, --accept-server %s lets the saved login go "
                        "to it.", changed)
        return changed

    def connection_problem(self, uuid):
        """Why this server is not connected, or None if nothing is wrong with
        it as far as we know. See the CONNECT_* constants.

        `CONNECT_BUSY` is answered from live state rather than from the ledger:
        a connect in flight is not a failure, and storing it would leave the
        verdict standing if that connect never came back. `_connecting` is the
        same reservation that refuses the second caller, so the two answers
        cannot disagree.
        """
        with self._client_lock:
            if uuid in self.clients:
                return None
            if uuid in self._connecting:
                return CONNECT_BUSY
            return self._connect_failures.get(uuid, (None, None))[0]

    def other_server(self, uuid):
        """The ServerId the user can choose to try this login on, when
        `connection_problem` is CONNECT_WRONG_SERVER. None once that server
        has refused the login."""
        with self._client_lock:
            return self._connect_failures.get(uuid, (None, None))[1]

    def uuid_for_client(self, client):
        """Our uuid for a live `JellyfinClient`, or None.

        The registry is uuid -> client, so this is the reverse read. It is
        the only way back from an object the media layer is holding to the
        server it came from, and `None` for a client we do not have
        registered -- including the fully-offline case, where there is no
        client at all.
        """
        if client is None:
            return None
        with self._client_lock:
            for uuid, candidate in self.clients.items():
                if candidate is client:
                    return uuid
        return None

    def server_is_local(self, uuid):
        """Is this server on our own network? ``True``/``False``, or ``None``
        when we have not connected to it and so have not asked.

        Resolved rather than read off the URL, which is the only way to be
        right about split-horizon DNS: a self-hoster's own domain answers
        with a LAN address at home and a public one from a hotel, and the
        address the user typed is identical in both.
        """
        with self._client_lock:
            return self._server_on_lan.get(uuid)

    def reauthenticate(self, uuid, username, password, address=None,
                       attempt=None, route=None):
        """Sign back in to a server we already have, keeping its identity.

        **The uuid has to survive**, which is why this exists at all instead
        of "remove it and add it again" -- the only route there was. That
        route mints a fresh uuid, and the uuid is what the download catalog's
        `server_uuid` column and the auto-download allow-list are written in:
        re-adding a signed-out server therefore orphaned every download made
        from it, from the user's point of view by deleting them, while they
        were doing the one thing the UI offered.

        Returns ``(uuid, reason)``, the shape ``retry_server`` already uses.
        The uuid is the login that was written, which is a new one when
        somebody else signed in (`_finalize_login`), and False on failure;
        then ``reason`` is a ``REAUTH_*`` constant or None, and it is what
        lets the form say the address named a different server rather than
        blaming the password.
        """
        attempt = attempt or self._begin_own(server=address or "",
                                             username=username)
        if attempt is None:
            return False, None
        client = None
        try:
            existing = self._saved_login(attempt.profile, uuid)
            if existing is None:
                return False, None
            # ``route``: one the caller chose already, dialled as it is.
            address = route or self._reauth_address(existing, address)
            client = self._client_for(attempt.profile)
            client.auth.connect_to_address(address)
            # Before the password goes out. The connect has already asked the
            # address who it is, so a server we are going to refuse need never
            # be handed the user's credentials on the way to being refused.
            if not self._replaces_the_same_server(
                    uuid, self._answering_server(client), [existing]):
                return False, REAUTH_WRONG_SERVER
            if not self.sign_ins.sending(attempt):
                return False, None
            result = client.auth.login(address, username, password)
            if "AccessToken" not in result:
                return False, None
            return self._finalize_login(client, username, attempt,
                                        dialled=address,
                                        replacing_uuid=uuid), None
        finally:
            self.sign_ins.finish(attempt)
            # As in `login`, and these are the paths a user retries: a wrong
            # address and a mistyped password. CR11.
            if client is not None:
                self._abandon(client)

    def _reauth_address(self, existing, address):
        """Where to sign back in. The form passes the saved address back, so
        "not typed" is "the same", and then it is the route a connect would
        take: signing in works at home where the remote name does not hairpin
        (#873). A saved address is dialled as it is. `_normalize_server` is
        for a typed one, and would add :8096 to one saved without its :80."""
        if not self._is_saved_address(address, existing):
            return self._normalize_server(address)
        routes = routes_for(existing, self._probe_server_id,
                            on_lan=resolved_host_is_private)
        return routes[0] if routes else existing.get("address")

    def reauthenticate_with_quick_connect(self, uuid, code_callback=None,
                                          address=None, attempt=None):
        """The passwordless half of `reauthenticate`, with the same promise
        about the uuid and the same ``(uuid, reason)`` return."""
        attempt = attempt or self._begin_own(server=address or "",
                                             waiting=True)
        if attempt is None:
            return False, None
        try:
            existing = self._saved_login(attempt.profile, uuid)
            if existing is None:
                return False, None
            address = self._reauth_address(existing, address)
            client, secret, code = self.quick_connect_initiate(
                address, attempt.profile)
            # Before the code is shown, for a stronger reason than the password
            # case: approving a Quick Connect request is something the user goes
            # and does in that server's own web session, so a code we mean to
            # refuse sends them somewhere else entirely to do nothing.
            if not self._replaces_the_same_server(
                    uuid, self._answering_server(client), [existing]):
                # Before `quick_connect_wait`, which is what would otherwise own
                # the tear-down. CR11.
                self._abandon(client)
                return False, REAUTH_WRONG_SERVER
            try:
                if code_callback is not None:
                    code_callback(code)
            except Exception:
                self._abandon(client)
                raise
            return self.quick_connect_wait(client, secret, attempt,
                                           replacing_uuid=uuid,
                                           dialled=address), None
        finally:
            self.sign_ins.finish(attempt)

    @staticmethod
    def _spawn(target, name, args=()):
        """Start a detached worker. The one place a thread is started for
        background work here, so a test about the *decision* such a worker
        makes can run it inline instead of racing the scheduler; the tests
        about the concurrency itself use the real one.
        """
        threading.Thread(target=target, args=args, name=name,
                         daemon=True).start()

    def _start_lan_probe(self, uuid, address):
        """Ask, off this thread, whether `address` is on our own network.

        **Never on the connect path.** `getaddrinfo` takes no timeout and
        cannot be given one -- `socket.setdefaulttimeout` does not reach it
        on glibc and is process-global besides -- so a stalled resolver
        asked inline holds a client that is already registered and usable,
        keeps the uuid's in-flight reservation occupied so every other
        connector for that server is turned away, and delays every later
        address in the same `_connect_all` chain. To choose an icon.

        One outstanding lookup per (server, address), so N reconnects
        against a stuck resolver leave one thread rather than N. A different
        address is a different question -- a server that moved -- so it gets
        its own token, and the older probe finds itself superseded rather
        than answering for an address this server no longer has.
        """
        with self._client_lock:
            current = self._lan_probe.get(uuid)
            if current is not None and current[1] == address:
                return
            self._lan_seq += 1
            token = self._lan_seq
            self._lan_probe[uuid] = (token, address)

        def work():
            self._finish_lan_probe(uuid, address, token,
                                   resolved_host_is_private(address))

        self._spawn(work, "lan-probe")

    def _finish_lan_probe(self, uuid, address, token, on_lan):
        """Record a locality answer, if it is still the one being waited on.

        Two ways it may not be. The lookup can be **superseded** -- a later
        connect for the same server at a different address -- which the
        token settles. Or the server can be **gone**: stop, removal and a
        user switch all take the client out of the registry, so asking
        whether it is still there covers the three with one question.
        """
        with self._client_lock:
            if self._lan_probe.get(uuid) != (token, address):
                return
            del self._lan_probe[uuid]
            if uuid not in self.clients:
                return
            if on_lan is None:
                self._server_on_lan.pop(uuid, None)
            else:
                self._server_on_lan[uuid] = on_lan

    def _credential(self, uuid):
        """The active profile's login under this uuid as it is now, or None."""
        return next((c for c in self.credentials if c.get("uuid") == uuid),
                    None)

    def _reconnect(self, uuid, offline_too=False):
        """Connect a saved login again after its token or addresses changed.
        Returns whether it connected; the caller announces that.

        `connect_client` alone does not do it: it says True for a client that
        is already registered, and False while another connect runs, and both
        of those are on what was saved before. So: wait for the running one,
        drop what is registered, connect what is saved now. If the running one
        outlasts the wait, the change is used at the next reconnect.

        Never while holding the sign-in slot: this can take a minute."""
        if settings.work_offline and not offline_too:
            return False
        deadline = time.monotonic() + RECONNECT_WAIT_SECS
        with self._connect_over:
            while uuid in self._connecting:
                left = deadline - time.monotonic()
                if left <= 0:
                    break
                self._connect_over.wait(left)
        self._disconnect_client(uuid=uuid)
        saved = self._credential(uuid)
        return saved is not None and self.connect_client(saved)

    def connect_client(self, server, do_retries=True, server_id=None):
        """Connect one of the active profile's logins and register it.

        ``server`` names the login; what is connected is the one saved under
        its uuid **now**, and nothing if there is none. Callers come here from
        waits that outlive a profile switch, a removal or a new sign-in (the
        cast verifier, a websocket's redial, a retry), holding the dict from
        before it.

        ``server_id`` is the user's "Try Anyway" (owner, 2026-12-13): if that
        other server is what answers, the login may go to it. Once that has
        worked the login is that server's, `Id` included, so its downloads
        stand as after removing the server and adding it again."""
        uuid = server["uuid"]

        # The lock only guards registry state; the network work below runs
        # outside it. Holding the lock across authenticate (10s+ timeouts)
        # would stall every reconnect loop and block shutdown for the full
        # HTTP timeout stack. A per-uuid reservation keeps concurrent
        # connectors (health check, websocket reconnect, the cast verifier)
        # from building duplicate clients for the same server.
        with self._client_lock:
            # `_switching`: the switch empties the registry before it swaps
            # the logins, and nothing would stop a client registered between.
            if self.is_stopping or self._switching.is_set():
                return False
            server = self._credential(uuid)
            if server is None:
                return False
            if uuid in self.clients:
                return True
            if uuid in self._connecting:
                return False  # another thread is already on it
            self._connecting.add(uuid)
            # Whose connect this is. Read under the lock the switch also
            # takes, so it cannot straddle one.
            generation = self._user_generation

        try:
            login = server
            client, failed, repaired, tried = self._authenticate_routes(login)
            if client is None:
                other = self._record_connect_failure(uuid, failed, server,
                                                     tried)
                # The verdict is read off the client first, then the client
                # goes -- nothing registers it, so nothing else would. CR11.
                self._abandon(failed)
                server_id = server_id or self.accept_server_id
                if other and other == server_id:
                    # Not before: the right server may be back, and the
                    # question may have been about a third one.
                    login = dict(server, Id=server_id)
                    client, failed, repaired, tried = \
                        self._authenticate_routes(login)
                    if client is None:
                        self._record_connect_failure(
                            uuid, failed, server, tried, refused=server_id)
                        self._abandon(failed)
            server["connected"] = client is not None
            if client is None:
                return False
            # `repaired`: a merged login (users.merge_twin_credentials)
            # carried spare tokens and one of them worked.
            renamed = self._take_server_news(server, client)
            if repaired or renamed or login is not server:
                with self._switch_lock:
                    if generation == self._user_generation:
                        if login is not server:
                            # Before the client is registered: what asks for
                            # a live client's server reads it from here.
                            server["Id"] = server_id
                        self.save_credentials()
                        if repaired and login is not server:
                            # The repair went to the copy.
                            self._keep_token(None, server.get("uuid"),
                                             server.get("AccessToken"),
                                             login["AccessToken"])

            # Register the client immediately; the cast/remote-control session
            # check (and its half-connect retries) runs in the background so
            # the UI isn't held up. See setup_client / _verify_connected.
            if do_retries:
                # Top-level connect: casting is unconfirmed until the verifier
                # says so — surfaced as "Connected (casting unavailable)" until
                # then. Reconnect paths without a verifier are left as-is.
                server["cast_ready"] = False
            self.setup_client(client, server, do_retries)
            registered = False
            with self._client_lock:
                if (not self.is_stopping
                        and uuid not in self._removed_uuids
                        and self._credential(uuid) is not None
                        and generation == self._user_generation):
                    self.clients[uuid] = client
                    if server.get("username"):
                        self.usernames[uuid] = server["username"]
                    registered = True
            if not registered:
                # stop() drained the registry while we were connecting, the
                # user removed this server mid-connect, or a user switch
                # landed while we were authenticating -- in the last case this
                # client belongs to the PREVIOUS account, and registering it
                # would expose it under the new user, in the server list and
                # on the home screen. Don't resurrect a client nothing can
                # see, that was just deleted, or that is no longer ours.
                #
                # **No verdict recorded, deliberately.** All three of those
                # take the server out of the UI that could ask -- the app is
                # closing, the credential is gone, or the profile changed (and
                # `switch_user` clears the ledger anyway). A reason filed here
                # would be about a server nothing is looking at, keyed by a
                # uuid another profile may hold. CR10.
                self._stop_client(client)
                return False
            with self._client_lock:
                self._connect_failures.pop(uuid, None)
            # Off this thread: the connect is finished and the client is
            # usable, and the only thing left is an unbounded name lookup
            # deciding an icon. See _start_lan_probe.
            # The route that actually answered, which may be the local one.
            self._start_lan_probe(uuid, tried[-1])
            return True
        finally:
            with self._connect_over:
                self._connecting.discard(uuid)
                self._connect_over.notify_all()
            # However it went: a home address helps most when the other one
            # cannot be reached.
            self._check_home_address(uuid)

    def unasked_home_address(self, profile, uuid):
        """What to ask the user of ``profile`` about this login, or None, also
        while another profile is active. No network and no lock: the render
        path asks."""
        return (self._unasked(self._credential(uuid))
                if profile == userManager.active_id else None)

    @staticmethod
    def _unasked(cred):
        """The unencrypted home address of a login whose user has not said
        yet whether it may be used, or None.

        Owner, 2026-12-12: "it asks the user once ... The choice is
        remembered". `allow_insecure_local` is that answer: True, False, or
        missing while nobody has given one."""
        if cred is None or cred.get("allow_insecure_local") is not None \
                or not needs_consent(cred):
            return None
        return cred["local_address"].rstrip("/")

    def _check_home_address(self, uuid):
        """Find out, off the connect path, whether that question is worth
        asking: only if the address answers as this server, and never when
        the encrypted one is itself on this network ("don't probe the http
        one") and answers. The probe carries no token."""
        if self.on_home_address is None or self.is_stopping:
            return
        with self._switch_lock:
            profile = userManager.active_id
            cred = dict(self._credential(uuid) or {})
        local = self._unasked(cred)
        if local is None:
            return
        look = (uuid, local)
        with self._client_lock:
            if look in self._home_checks:
                return
            self._home_checks.add(look)

        def work():
            try:
                if address_is_home(cred, self._probe_server_id,
                                   resolved_host_is_private):
                    return
                if not is_login_server(cred, self._probe_server_id(local)):
                    return
            finally:
                with self._client_lock:
                    self._home_checks.discard(look)
            if self.unasked_home_address(profile, uuid) == local:
                self.on_home_address(profile, uuid, local)

        self._spawn(work, "home-address")

    def answer_home_address(self, profile, uuid, address, allow):
        """Remember the user's answer for this login, whatever its home
        address becomes later, and take the new route if it was yes. The
        answer is about ``address``, so one the login no longer has is
        dropped: the next connect asks about the new one."""
        with self._switch_lock:
            cred = next((c for c in self._logins_of(profile)
                         if c.get("uuid") == uuid), None)
            if self._unasked(cred) != address:
                return
            cred["allow_insecure_local"] = bool(allow)
            self._save_login_of(profile, cred)
        if allow and self._reconnect(uuid):
            self.on_server_connected()

    def _take_server_news(self, server, client):
        """Copy what the server said about itself to the saved login, which
        `_authenticate_routes` connected a copy of. Never the address or the
        token: those are the login's own, and the apiclient changes both.
        Returns whether it is worth writing to disk."""
        said = self._answering_server(client)
        renamed = False
        for key in ("Name", "Version"):
            if said.get(key) and said[key] != server.get(key):
                server[key] = said[key]
                renamed = True
        if said.get("DateLastAccessed"):
            server["DateLastAccessed"] = said["DateLastAccessed"]
        return renamed

    def set_local_address(self, uuid, local_address, allow_insecure=None):
        """Set (or, given nothing, clear) a login's local route and the
        consent for an unencrypted one. Returns ``(ok, status)``.

        ``allow_insecure`` None is "the user did not say", which leaves an
        earlier answer alone, and the question open if there is none.

        Saved even when it does not answer right now -- it is typed at the
        café as often as at home -- because nothing is sent to it until a
        connect has probed it as this server (`routes_for`). One that answers
        as a *different* server is refused: that is a wrong address, not an
        absent one. In offline mode nothing is asked, and the next connect
        finds out."""
        attempt = self.sign_ins.begin(
            Attempt(profile=userManager.active_id, kind=ADDRESS))
        if attempt is None:
            return False, LOCAL_BUSY
        try:
            existing = self._saved_login(attempt.profile, uuid)
            if existing is None:
                return False, None
            local = (local_address or "").strip()
            status = None
            if local:
                local = self._normalize_server(local)
                if not extract_host(local):
                    return False, None
                if not settings.work_offline:
                    answered = self._probe_server_id(local)
                    if answered and not is_login_server(existing, answered):
                        return False, LOCAL_WRONG_SERVER
                    status = (LOCAL_ANSWERED if answered
                              else LOCAL_NOT_ANSWERING)
            with self._switch_lock:
                cred = self._credential(uuid)
                if cred is None or not self.sign_ins.commit(attempt):
                    return False, None
                # "" and not a missing key: cleared is an answer, and the
                # next sign-in must not fill it in again (`_carry_routes`).
                cred["local_address"] = local
                if allow_insecure is not None:
                    cred["allow_insecure_local"] = bool(allow_insecure)
                if not self.save_credentials():
                    # Still in memory, so the next save that works has it.
                    return False, None
        finally:
            self.sign_ins.finish(attempt)
        # The route is chosen at connect, so take the new one now rather than
        # at the next reconnect. Connected or not: this is what can fix it.
        if self._reconnect(uuid):
            self.on_server_connected()
        return True, status

    @staticmethod
    def _is_saved_address(address, existing):
        if not address:
            return True
        saved = (existing.get("address") or "").rstrip("/")
        return address.rstrip("/") == saved

    def _local_address_offer(self, client, server):
        """``LocalAddress`` from the server, when it answers as this server.
        Best effort: any failure is no offer, never a failed sign-in."""
        address = (server.get("address") or "").rstrip("/")
        if address_rank(address) == RANK_LAN:
            # Typed as a LAN or loopback address already: that IS the local
            # route. Offering another one would silently route around
            # whatever the user pointed at -- a proxy on this machine, or
            # the e2e suite's relay, whose outages then never happened.
            return None
        try:
            info = client.auth.API.get_public_info(address,
                                                   client.auth.session)
            local = ((info or {}).get("LocalAddress") or "").rstrip("/")
            if not local or local == address:
                return None
            if self._probe_server_id(local) != server.get("Id"):
                return None
            return local
        except Exception:
            log.debug("No local address offer for %s", address, exc_info=True)
            return None

    def _probe_server_id(self, address):
        """The ServerId ``address`` answers with, or None. Unauthenticated (a
        fresh client holds no token) and short: it gates the local route on
        every connect, so away from home it must cost seconds, not the
        apiclient's default timeout."""
        client = self.client_factory()
        try:
            response = client.auth.API.send_request(
                address.rstrip("/"), "system/info/public", timeout=2,
                session=client.auth.session)
            if response.status_code != 200:
                return None
            return (response.json() or {}).get("Id")
        except Exception:
            return None
        finally:
            self._abandon(client)

    @staticmethod
    def _server_at(client, address):
        """The ServerId ``address`` answers with, or None. No token."""
        try:
            return (client.auth.API.get_public_info(
                address, client.auth.session) or {}).get("Id")
        except Exception:
            log.debug("Could not ask %s which server it is", address,
                      exc_info=True)
            return None

    def _may_have_token(self, server, address, client):
        """Is ``address`` answering as the server this login is for? A login
        saved without an `Id` has nothing to compare, and is let through."""
        found = self._server_at(client, address)
        if not found:
            return False
        if not server.get("Id") or is_login_server(server, found):
            return True
        log.warning("%s answers as another server (%s, not %s). The saved "
                    "login was not sent to it.", address, found, server["Id"])
        return False

    def _authenticate_routes(self, server, routes=None, profile=None):
        """Sign ``server`` in over its routes (`routes_for`), local first.
        ``routes`` is for a caller that has already worked them out: doing it
        twice probes the home address twice. ``profile`` is whose login it is,
        when that is not the active one.

        **No route gets the token before it has said which server it is**, the
        saved address included (owner, 2026-12-13). One that does not say gets
        nothing: the apiclient would ask it the same and give up.

        Returns ``(client, None, repaired, tried)`` on success, else
        ``(None, last_failed_client, False, tried)``; the caller reads its
        verdict off the failed client and then abandons it. ``repaired`` says
        a merged login's spare tokens were settled (one of them may now be
        the token); ``tried`` is the addresses in order, so on success the
        last one is the one that answered.

        **A copy of the credential per attempt.** On a 401 the apiclient
        blanks ``AccessToken`` on the dict it was handed (http.py,
        ``revoke_token``); handing it the saved credential would wipe the
        token the next route needs.
        """
        # `on_lan` resolves the saved address's name, which `_start_lan_probe`
        # keeps off this path because getaddrinfo cannot be bounded. Here it
        # decides the route, and only a login with a local address asks it.
        # It can cost a stalled resolver's whole wait: a numeric home address
        # would connect without that name. The order is the owner's all the
        # same (2026-11-22): an address that is itself on this network wins.
        if routes is None:
            routes = routes_for(server, self._probe_server_id,
                                on_lan=resolved_host_is_private)
        tokens = [server.get("AccessToken")]
        tokens += [t for t in (server.get("_alt_tokens") or ())
                   if t and t not in tokens]
        failed = None
        tried = []
        for route in routes:
            tried.append(route)
            if failed is not None:
                self._abandon(failed)
            failed = self._client_for(profile)
            # `routes_for` has just asked the home address.
            if route == server.get("address") \
                    and not self._may_have_token(server, route, failed):
                continue
            for n, token in enumerate(tokens):
                if n:
                    self._abandon(failed)
                client = self._client_for(profile) if n else failed
                attempt = dict(server, address=route, AccessToken=token)
                state = client.authenticate({"Servers": [attempt]},
                                            discover=False)
                if state["State"] == CONNECTION_STATE["SignedIn"]:
                    repaired = bool(server.get("_alt_tokens"))
                    if repaired:
                        server["AccessToken"] = token
                        server.pop("_alt_tokens", None)
                    return client, None, repaired, tried
                failed = client
        if failed is None:
            # No route at all (no address): a client to read a verdict off.
            failed = self._client_for(profile)
        return None, failed, False, tried

    def _disconnect_client(self, uuid: Optional[str] = None, server=None,
                           expected_client=None):
        """Remove and stop the registered client. With expected_client, only
        act if that exact instance is still the registered one — a probe that
        raced a reconnect must not tear down the healthy replacement. Returns
        True if a client was removed."""
        with self._client_lock:
            if uuid is None and server is not None:
                uuid = server["uuid"]

            client = self.clients.get(uuid)
            if client is None:
                return False
            if expected_client is not None and client is not expected_client:
                return False

            if server is not None:
                server["connected"] = False

            del self.clients[uuid]
        # Silence before stopping: the WSClient thread fires one final
        # WebSocketDisconnect when its loop exits, even on an intentional
        # stop; letting it reach the reconnect handler would tear down or
        # rebuild a server we just deliberately disconnected.
        client.callback = lambda *_: None
        client.callback_ws = lambda *_: None
        self._stop_client(client)
        try:
            self.on_servers_changed()
        except Exception:
            log.debug("servers-changed notification failed", exc_info=True)
        return True

    def switch_user(self, user_id):
        """Disconnect the active user's servers and connect ``user_id``'s.

        The heavy connect_all() runs after the swap with the switch flag
        cleared, so the health check can help it along and shutdown stays
        responsive. Returns True on a successful (attempted) switch, False if
        the target user doesn't exist. A target with no servers is still a
        successful switch — it simply lands on the login screen."""
        # Serialize switches; the flag makes the health check / reconnect loops
        # stand down while we drain and swap the registry.
        with self._switch_lock:
            if self.is_stopping:
                return False
            target = userManager.get(user_id)
            if target is None:
                return False
            if user_id == userManager.active_id and self.clients:
                return True  # already here and connected; nothing to do

            self._switching.set()
            try:
                # BEFORE the drain, not after the swap: a connect that
                # completes between stop_all_clients() and the bump would
                # otherwise still match the generation it captured, register
                # into the just-emptied registry, and survive -- nothing
                # drains it a second time. Bumping first makes every connect
                # already in flight stale for the whole of the switch.
                with self._client_lock:
                    self._user_generation += 1
                # Persist whatever the active user currently has, then tear its
                # live clients down.
                self.save_credentials()
                self.stop_all_clients()
                # Swap identity + credentials to the target user.
                userManager.set_active(user_id)
                self._adopt_active_user()
                # A fresh profile starts with clean per-uuid state: a
                # removal ledger that would suppress its reconnects, and every
                # answer about a server from before the switch.
                with self._client_lock:
                    self._removed_uuids.clear()
                    self._forget_server_state()
            finally:
                self._switching.clear()

        # `connect_all` is also the catalog sweep's trigger for the new
        # profile: it refills the connected set with this profile's uuids and
        # the sync worker reads that edge. There was an explicit
        # `syncManager.request_profile_sweep()` here; D1 deleted it, and the
        # note where it used to live says why each of its three effects was
        # unnecessary or deliberately dropped.
        self.connect_all()
        return True

    def remove_all_clients(self):
        self.stop_all_clients()
        with self._switch_lock:
            self.credentials = []
            # A set-aside login holds a live token, and `clear` removes
            # every login.
            userManager.set_active_credentials([], forget_dormant=True)

    def stop_all_clients(self):
        with self._client_lock:
            clients, self.clients = dict(self.clients), {}
        for client in clients.values():
            self._stop_client(client)

    def _server_is_connected(self, server):
        """Whether this *server* already has a live client — not whether this
        particular credential does.

        ``_connect_all`` groups credentials by server ``Id`` into serial
        fallback chains and stops at the first address that answers,
        deliberately: several addresses for one server (a LAN IP and a
        hostname, say) are alternative routes to it rather than several
        servers, and racing them lets a worse route win. Everything that
        reconnects afterwards has to ask that same question or it quietly
        undoes it — the registry, the in-flight reservation and the removal
        tombstones are all keyed by ``uuid``, so the *other* address of a
        server that is already up looks disconnected and gets connected too.

        The result is two clients and two websockets on one ``device_id``
        under a single server session, so which socket a remote-control
        command reaches becomes whichever the server saw last; and
        ``_collect_servers`` is uuid-keyed too, so the same box appears twice
        in the switcher and on the home screen. Nothing ever collapses the
        pair: ``remove_client`` takes one uuid.

        This does mean two accounts on one server share one client, which is
        already true of startup — the chain covers them both. Consistent and
        limited beats inconsistent.
        """
        if server["uuid"] in self.clients:
            return True
        server_id = server.get("Id")
        if not server_id:
            return False
        return any(other.get("Id") == server_id and other["uuid"] in self.clients
                   for other in list(self.credentials))

    def check_all_clients(self):
        if settings.work_offline:
            return  # don't touch the network in offline mode
        if self._switching.is_set():
            # A user switch is tearing down/standing up clients; a health tick
            # that captured the old credential list mid-swap could otherwise
            # reconnect a just-disconnected server. Skip this tick.
            return
        log.info("Performing client health check...")
        # Iterate credentials so validate_client gets the server dict: on a
        # failed check it disconnects the client, and the retry pass right
        # below then reconnects it in the same tick.
        for server in list(self.credentials):
            client = self.clients.get(server["uuid"])
            if client is not None:
                self.validate_client(client, server=server)
        # Retry credentials that aren't currently connected. Without this, a
        # server that fails the initial connect (e.g. shim started before LAN
        # was up) is never tried again until the user restarts the app —
        # the long-standing reliability hole behind issues #344 / #410.
        # No pre-probe is needed: authenticate() resolves through the
        # apiclient's connect_to_server, whose first step is a single
        # get_public_info with a 5-second timeout and no retries, so a dead
        # (even SYN-blackholed) server costs this loop ~5s per tick.
        reconnected = False
        for server in list(self.credentials):
            if not self._server_is_connected(server) and not self.is_stopping:
                log.info(
                    "Health check: retrying disconnected server %s",
                    server.get("address"),
                )
                if self.connect_client(server, do_retries=False):
                    reconnected = True
        if reconnected:
            # The server is browsable again; without this the UI never learns
            # (a server that was offline at startup stayed missing from the
            # browser until an app restart).
            self.on_server_connected()

    @property
    def is_stopping(self):
        return self._stop_event.is_set()

    def stop(self):
        # Flag first so no in-flight connect_client registers a new client
        # after we've drained the registry; setting the event also wakes
        # every sleeping reconnect/retry loop.
        self._stop_event.set()

        if self.health_check:
            self.health_check.stop()
            self.health_check = None

        self.stop_all_clients()

    def get_username_from_client(self, client):
        # This is kind of convoluted. It may fail if a server
        # was added before we started saving usernames.
        for uuid, client2 in self.clients.items():
            if client2 is client:
                if uuid in self.usernames:
                    return self.usernames[uuid]
                for server in self.credentials:
                    if server["uuid"] == uuid:
                        return server.get("username", "Unknown")
                break

        return "Unknown"


clientManager = ClientManager()
