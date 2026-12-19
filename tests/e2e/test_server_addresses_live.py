"""#873 against a real server: one account added at two addresses.

The server keeps one token per (user, device) and revokes the previous one
when it issues the next, so two saved logins for one account on one device
id always left one of them dead (measured on 10.11 and 12.x). This signs in
through the real `ClientManager.login` at both addresses of one server and
asks the server itself whether what was saved still works.

Run in a child process with its own `--config` and its own device id:
`ClientManager` and `userManager` are module singletons that read the real
config dir otherwise, and a login on a running e2e account's device id would
revoke that test's session (`_e2e.Session` docs).
"""

import json
import os
import subprocess
import sys
import tempfile
import shutil
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import _e2e  # noqa: E402
from test_offline_sync import _ports_second_door, _server_id_at  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(HERE))

_CHILD = r'''
import json, os, sys, urllib.request, urllib.error
config, first, second, device = sys.argv[1:5]
sys.argv = [sys.argv[0], "--config", config]
sys.path.insert(0, %(here)r)
import _accounts
from jellyfin_mpv_shim.conf import settings
settings.load(os.path.join(config, "conf.json"))
from jellyfin_mpv_shim.clients import clientManager
clientManager.load_credentials()
clientManager.device_id = device
pw = _accounts.password_for("qa-user", first)

def status(base, token):
    req = urllib.request.Request(base + "/Users/Me", headers={
        "Authorization": 'MediaBrowser Token="%%s"' %% token})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code

out = {"logins": [clientManager.login(first, "qa-user", pw),
                  clientManager.login(second, "qa-user", pw)]}
out["live_clients"] = len(clientManager.clients)
out["creds"] = [{"address": c.get("address"),
                 "local_address": c.get("local_address"),
                 "valid": [status(first, c.get("AccessToken")),
                           status(second, c.get("AccessToken"))]}
                for c in clientManager.credentials]
clientManager.stop()
print("RESULT " + json.dumps(out), flush=True)
os._exit(0)
'''


@_e2e.require_server
class OneAccountAtTwoAddressesTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        base = _e2e.SERVER.rstrip("/")
        door = (os.environ.get("JMS_E2E_SERVER_DOOR", "").rstrip("/")
                or _ports_second_door(base))
        if not door or _server_id_at(door) != _server_id_at(base):
            raise unittest.SkipTest(
                "no second address for this server here (set "
                "JMS_E2E_SERVER_DOOR; see tests/e2e/README.md)")
        cls.base, cls.door = base, door

    def test_both_addresses_are_one_working_login(self):
        config = tempfile.mkdtemp(prefix="jms-e2e-873-")
        self.addCleanup(shutil.rmtree, config, ignore_errors=True)
        proc = subprocess.run(
            [sys.executable, "-c", _CHILD % {"here": HERE}, config,
             self.base, self.door, _e2e.DEVICE_PREFIX + "qa-user-873"],
            cwd=REPO, capture_output=True, text=True, timeout=180)
        line = next((ln for ln in proc.stdout.splitlines()
                     if ln.startswith("RESULT ")), None)
        self.assertIsNotNone(line, "the child did not report:\n%s\n%s"
                             % (proc.stdout[-2000:], proc.stderr[-4000:]))
        out = json.loads(line[len("RESULT "):])
        self.assertTrue(out["logins"][0])
        self.assertEqual(out["logins"][0], out["logins"][1],
                         "the second address is not the same login")
        self.assertEqual(1, len(out["creds"]),
                         "the second address was saved as a second login: %r"
                         % out["creds"])
        self.assertEqual([200, 200], out["creds"][0]["valid"],
                         "the saved token is not accepted at both addresses")
        self.assertEqual(1, out["live_clients"],
                         "a second client was registered for one server")

    def test_the_reporters_profile_is_merged_and_connects(self):
        """The upgrade path: a users.json saved by an older build with the
        account at both addresses, one of the two tokens already revoked by
        the other's login. Arranged so the merged login's leading token is
        the DEAD one and the live one is the spare -- the case where only a
        real connect can say which works."""
        self._upgrade("plain")

    def test_so_is_one_whose_dead_login_lost_its_user_id(self):
        """v3.3.0 could save a login after the server refused its token, with
        the `UserId` blanked too. First in the list here, so it is the one
        the live login is folded into."""
        self._upgrade("blanked")

    def _upgrade(self, shape):
        config = tempfile.mkdtemp(prefix="jms-e2e-873u-")
        self.addCleanup(shutil.rmtree, config, ignore_errors=True)
        proc = subprocess.run(
            [sys.executable, "-c", _UPGRADE % {"here": HERE}, config,
             self.base, self.door, _e2e.DEVICE_PREFIX + "qa-user-873u",
             shape],
            cwd=REPO, capture_output=True, text=True, timeout=180)
        line = next((ln for ln in proc.stdout.splitlines()
                     if ln.startswith("RESULT ")), None)
        self.assertIsNotNone(line, "the child did not report:\n%s\n%s"
                             % (proc.stdout[-2000:], proc.stderr[-4000:]))
        out = json.loads(line[len("RESULT "):])
        self.assertEqual(["kept"], [c["uuid"] for c in out["creds"]],
                         "the two logins were not merged: %r" % out["creds"])
        self.assertEqual({"folded": "kept"}, out["merged"])
        self.assertEqual("kept", out["last_server"])
        self.assertEqual(1, out["live_clients"],
                         "the merged login did not connect")
        self.assertEqual([200, 200], out["saved_token_valid"],
                         "the token written back is not the live one")


#: Build the reporter's users.json against the real server, then start the
#: client manager on it the way a launch does.
_UPGRADE = r'''
import json, os, sys, urllib.request, urllib.error
config, first, second, device, shape = sys.argv[1:6]
# --config FIRST, before anything imports the app: importing it parses
# sys.argv once, and without this users.json is the developer's real one.
sys.argv = [sys.argv[0], "--config", config]
sys.path.insert(0, %(here)r)
# Not _e2e: it brings in the integration harness, which points the app at a
# config dir of its own. A bare sign-in, with this device id.
import _accounts

def sign_in(base):
    req = urllib.request.Request(
        base + "/Users/AuthenticateByName", method="POST",
        data=json.dumps({"Username": "qa-user", "Pw":
                         _accounts.password_for("qa-user", base)}).encode(),
        headers={"Content-Type": "application/json", "Authorization":
                 'MediaBrowser Client="jms-e2e", Device="jms-e2e", '
                 'DeviceId="%%s", Version="1"' %% device})
    with urllib.request.urlopen(req, timeout=20) as r:
        body = json.load(r)
    return body["AccessToken"], body["User"]["Id"]

# Signing in at `first` after `second` revokes second's token.
dead_token, _uid = sign_in(second)
live_token, user_id = sign_in(first)
with urllib.request.urlopen(first + "/System/Info/Public", timeout=10) as r:
    server_id = json.load(r)["Id"]
cred = {"Id": server_id, "UserId": user_id, "Name": "QA",
        "username": "qa-user"}
logins = [dict(cred, uuid="kept", address=first, AccessToken=live_token),
          dict(cred, uuid="folded", address=second, AccessToken=dead_token)]
if shape == "blanked":
    from jellyfin_mpv_shim.clients import clientManager as cm
    # The real refusal, by the real apiclient, of the token that died.
    client = cm.client_factory()
    client.authenticate({"Servers": [dict(logins[1], uuid="kept")]},
                        discover=False)
    dead = client.auth.credentials.get_credentials()["Servers"][0]
    cm._abandon(client)
    assert (dead["UserId"], dead["AccessToken"]) == (None, None), dead
    logins = [dict(dead, username="QA-User"), dict(logins[0], uuid="folded")]
users = {"active": "p0", "users": [{
    "id": "p0", "name": "(default)", "device_id": device, "default": True,
    "last_server": "folded", "credentials": logins}]}
os.makedirs(config, exist_ok=True)
with open(os.path.join(config, "users.json"), "w") as fh:
    json.dump(users, fh)

from jellyfin_mpv_shim import conffile
assert conffile.confdir("jellyfin-mpv-shim") == os.path.abspath(config), \
    "refusing to touch a config dir that is not the test's"
from jellyfin_mpv_shim.conf import settings
settings.load(os.path.join(config, "conf.json"))
from jellyfin_mpv_shim.clients import clientManager
from jellyfin_mpv_shim.users import userManager
clientManager.load_credentials()
clientManager._connect_all()
out = {"creds": [{"uuid": c.get("uuid")} for c in clientManager.credentials],
       "live_clients": len(clientManager.clients),
       "merged": userManager.merged_logins(),
       "last_server": userManager.get_last_server()}
clientManager.stop()
with open(os.path.join(config, "users.json")) as fh:
    saved = json.load(fh)["users"][0]["credentials"][0]["AccessToken"]

def status(base, token):
    req = urllib.request.Request(base + "/Users/Me", headers={
        "Authorization": 'MediaBrowser Token="%%s"' %% token})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code

out["saved_token_valid"] = [status(first, saved), status(second, saved)]
print("RESULT " + json.dumps(out), flush=True)
os._exit(0)
'''


if __name__ == "__main__":
    unittest.main()
