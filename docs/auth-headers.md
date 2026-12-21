# Where the access token may go

The Jellyfin access token authenticates every request this client makes. mpv
makes some of them on our behalf — the stream, and every external subtitle
sidecar — and there are two ways to give it the credential:

- **`Authorization: MediaBrowser Token="…"`**, via mpv's `http-header-fields`.
  The scheme that is *not* gated behind `EnableLegacyAuthorization`, and the
  one that keeps the token out of logs, out of `ps` output and out of every
  proxy in the path.
- **`?ApiKey=…`** in the URL. `ApiKey`, not `api_key`: the server reads both
  in the same place, but `api_key` is gated on `EnableLegacyAuthorization`,
  off by default from Jellyfin v12.

Everything awkward here follows from one fact: **`http-header-fields` is
global and persistent.** It applies to every request mpv makes, not just the
one we set it for, and mpv is not re-created between queue items
(`docs/mpv-backends.md` section 6). So a per-item decision has to be
implemented on an option with no per-item scope.

The tables below are enforced by `tests/test_auth_header_truth_table.py`.

## 1. Two decisions, at two times

| | Where | When | Asks |
|---|---|---|---|
| **A** | `_apply_auth_headers` (`player.py`) | before the URL is built | may mpv hold our header at all? |
| **B** | the `same_origin` check in `play()` | after the URL is built | does the media actually come from us? |

Neither can move. A has to precede the URL because `_get_url_from_source`
needs to know whether the URL must carry a token itself. B has to follow it
because the stream's host does not exist until PlaybackInfo has run.

## 2. Decision A — is the header installed?

Every row after the first answers "no", and **every "no" must still clear the
option**: the previous item's token is sitting in it, and declining to set a
new one is not the same as taking the old one back. The clear is at the top of
the function rather than on each `return False` for exactly that reason.

| Condition | Installed | Why |
|-----------|-----------|-----|
| all clear | yes | the ordinary case |
| mpv is not alive | no | the handle is dead and `_ensure_mpv` re-creates it moments later, holding no header of ours. Writing a property on a destroyed libmpv handle takes the process with it, so this returns *before* the clear as well |
| no client | no | a half-built client must answer "no header", not `AttributeError` out of a start |
| the header cannot be built | no | same |
| the header carries no `Token=` | no | an unauthenticated probe. Claiming success would strip a URL that needs one |
| the item has a **foreign subtitle host** | no | `http-header-fields` is global: mpv would send our token to whoever hosts that subtitle. There is no per-URL header option, so the only safe answer is not to set it |
| mpv refuses the option | no | fall back to the URL |

`foreign_subtitle_hosts()` reads each subtitle's **`Path`**, not its
`DeliveryUrl`, because this has to be answerable before PlaybackInfo. The
server sets `IsExternalUrl` exactly when `Path` is already an absolute
`http(s)` URI (`StreamInfo.cs:1264-1274`), so the same test on `Path` is the
honest pre-check. Both sides fail closed, and they have to, because only one of them can. A
raise that escapes the check is caught by `_apply_auth_headers`, which then
answers "foreign". A failure *inside* it — `auth.server` unparseable, or a
malformed port — never reaches the caller at all, so the function answers
`{"unknown"}` itself. Returning an empty set there reads to the caller as
"nothing foreign", and it installs the header: the one shape where a guard
above cannot help, whatever the caller does.

**`IsExternalUrl` does not mean "third party."** It means the path was
absolute, which is often the same host (a plugin, a co-located file server)
and sometimes not, and the DTO does not say which. So the test everywhere in
this codebase is the origin, never the flag: `utils.same_origin`, one
implementation, used by the player, the sync downloader **and
`foreign_subtitle_hosts`** — which for a long time kept its own copy of the
tuple comparison while this paragraph claimed otherwise.

That copy is why the port rule is worth stating: an origin compares
scheme, host and port, and **a port the URL does not spell out is the
scheme's default**. Comparing raw ports made `https://host` and
`https://host:443` two origins, so a sidecar on our own server, written with
its port, was ruled foreign — which refuses the header *and* makes
`reauthorize_sidecars` skip it, leaving that URL with no credential of any
kind. `tests/test_auth_header_truth_table.py` pins the two against each
other, so a second copy fails the suite rather than the invariant.

## 3. The invariant across both

> **If mpv is not carrying our header, our own same-origin sidecar URLs must
> carry a token themselves.**

`map_streams` builds a sidecar URL from its `DeliveryUrl` and deliberately
adds no token, on the assumption the header will cover it. So every path that
ends with the header off strands those URLs with no credential at all — a 401
and no captions.

This is stated once, on the *outcome* (`if not video.auth_via_header:` in
`play`), and not per branch. It used to live inside decision B's revoke, which
is one of the several ways the header ends up off — and the miss was worse
than random, because decision A's most likely refusal is the foreign-subtitle
one, where the reason the header is declined **is** that the item has external
subtitles. There is always one of ours beside the third-party one.

`reauthorize_sidecars` is same-origin-gated and idempotent, which is what
makes saying it once for every outcome safe where saying it per branch was
not. A sidecar on somebody else's host still gets nothing, which is the rule
the whole subsystem exists to enforce; `test_and_the_foreign_one_still_gets_nothing`
is the control on that.

Decision B's other half: when the header is revoked because the *media* is on
another host, the URL is left as the server gave it and never gains a token.
That is correct — `_get_url_from_source` returns a foreign path unchanged and
has nothing to lose.

## 4. The same rule in the downloader

`sync/manager.py` fetches media, artwork, trickplay tiles, subtitles and
playlist posters itself, and authenticates all of them through one function,
`_headers_for`. It is one function rather than a line per call site because
the call sites *were* the failure mode: the subtitle sidecar was converted to
the header and the other six requests were not, so an offline download went on
fetching everything else with `?ApiKey=` in the URL. Six of the seven swallow
their own exceptions, so against a proxy requiring the header they fail
silently — the download completes and the artwork is simply absent.

`tests/test_sync_auth_headers.py` enumerates the call sites so a new one
cannot repeat it. Add a request to that module and add it to that test.

## 5. Which address the token goes to (#873)

A saved login is **one per account** — `(profile, ServerId, UserId)`. It holds one token, its `address`,
and optionally a `local_address`. Two logins for one account used to mean two tokens on one device id,
and the server revokes a device's previous token when it issues a new one. So one of the pair was
always dead.

`clients.routes_for` decides where a connect sends the token, and re-auth and `credential_client` ask
it the same question. **If the saved address is itself on this network** (its name resolves to a
private address, `utils.resolved_host_is_private`, the server icon's question) **and answers**, it is
used and nothing else is tried. That holds for http and https alike, so a reverse proxy on the LAN is
never routed around (owner, 2026-11-22). It has 2 seconds, name lookup included
(`ADDRESS_HEAD_START_SECS`): with split-horizon DNS the public address can be dead at home (owner,
2026-12-13). Otherwise it tries the local route first, then the address. The local
route is tried only if:

- **it answers `/System/Info/Public` with this server's `Id`**. This check is unauthenticated: the
  probe client holds no token. It is what keeps the token away from some other device sitting at that
  LAN IP on a network that reuses the range (owner ruling, 2026-11-22);
- **if the address is https and the local route is http**, two more conditions hold:
  - the user has consented (`allow_insecure_local`);
  - the local host is a private or Tailscale address *literal*. Any such address, on whatever network
    this machine is (owner, 2026-12-12): whether the server is there is the probe's question. A
    hostname never qualifies, whatever it resolves to, so a public name that hairpins back through
    the router is not "local".

  So with consent, a device on another network that reuses the range and poses as this server gets the
  token over http. That is what the consent is for, and what its text says.

  **The consent is asked for once** (owner, 2026-12-12). `allow_insecure_local` is True, False, or
  missing while nobody has answered; every way out of the question is an answer, and it belongs to the
  login, whatever its home address becomes. After each connect, worked or not,
  `_check_home_address` looks, off the connect path, whether the question is worth asking: not when
  the https address is itself on this network and answers there, and only when the home address answers as this server.
  **Signing in over the home address is a yes too**, also after an earlier no (owner, 2026-12-13): the
  user signed in by that address (`_carry_routes`). Not when an https address was typed and the server
  merely reports the home one.
  The browser asks when it has room (`DialogsMixin._ask_home_address`). The box in the Local Address
  dialog is the same answer, and only if it was changed. The command line has nobody to ask, so it
  never probes and never uses such an address unless the GUI got a yes or a login was signed in over
  it, merged ones included (`users._fold`).

**The saved address has to say who it is as well**, https included (owner, 2026-12-13).
`_authenticate_routes` asks it for its `Id`, with no token, before every connect, and
`credential_client` before it hands out a client. If another server answers, the token stays here, the
connect fails as `CONNECT_WRONG_SERVER`, and the failure screens offer "Try Anyway".
That names the server the question was about (`other_server`): `connect_client` first signs in as
usual, and only if that one is still what answers does the login go to it. Nothing is saved until it
has worked; then the login's `Id` becomes that server's. Its downloads are not carried over (owner,
2026-12-13, "I don't want to turn this into a special case"): they stand as after removing the server
and adding it again. The old copies stay on disk and play offline, they are not marked on the new
server, and playback progress not yet sent stays under the old one. On the command line
`--accept-server ID` is the same answer, for every connect of that run. The check is made at each
connect, not at each request. A login saved without an `Id` is let through.

`clients.address_rank` sorts addresses by how public the literal is: LAN, then Tailscale, then public
(every hostname, `*.ts.net` included). Of a login's two addresses the more public is `address` and
the other `local_address`, whichever was signed in to first. A new address of the same kind replaces
the old one, so a third kind replaces one of the pair.

Each attempt gets its own copy of the credential, because on a 401 the apiclient blanks the token on
the dict it was handed.

A redirect of an HTTP request cannot carry the token off a route: `requests` strips `Authorization`
on a cross-host redirect, and the apiclient follows redirects itself only on the unauthenticated
connect probe. **The WebSocket can**: its library follows a `ws://` or `wss://` `Location` and sends
the header along. Blocking that is for the apiclient.

Profiles saved with two logins for one account are merged on load (`users.merge_twin_credentials`).
The first keeps its uuid; the addresses and the token come from the most recently used
(`DateLastAccessed`; list order where one of them has none). **A login keeps one public address**: a
second one replaces it, with no fallback between the two, and two profiles signed in as the same
person keep both, since each profile has its own device id (owner, 2026-12-12). A login whose `UserId`
was blanked with a refused token, which v3.3.0 could save, is merged by server and user name.
The folded uuid → kept uuid map stays in `users.json`. The catalog applies it on every open, so one
restored from its `.bak` is remapped too. `shader_profiles.json` needs none: its keys name the server.

`credential_client`, which downloads for a profile that is not active, signs in over the same routes
and spare tokens as a connect does, and saves a spare that works to the login's own profile.

`tests/test_server_addresses.py` pins all of this.
