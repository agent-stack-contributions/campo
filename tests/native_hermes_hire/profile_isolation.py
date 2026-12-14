"""Qualify two native Hermes profiles on separate recipe-owned hosts."""

import argparse
import contextlib
import json
import secrets
import tempfile
from pathlib import Path

from .check import PYTHON, RECIPE
from .transport import docker

CREATE = """
import json, time, urllib.request
from pathlib import Path
import sys
name=sys.argv[1]
token=Path('/run/secrets/hermes-admin').read_text().strip()
base='http://127.0.0.1:9119'
headers={'X-Hermes-Session-Token':token, 'Content-Type':'application/json'}
def call(path, method='GET', body=None):
    req=urllib.request.Request(base+path, method=method, headers=headers,
        data=json.dumps(body).encode() if body is not None else None)
    with urllib.request.urlopen(req, timeout=4) as r:
        return json.load(r)
for _ in range(30):
    try:
        call('/api/profiles'); break
    except OSError:
        time.sleep(1)
else:
    raise RuntimeError('Dashboard did not become ready')
call('/api/profiles','POST',{'name':name,'mirror_credentials':False,'share_auth':False,'no_skills':True})
call('/api/env','PUT',{'profile':name,'key':'API_SERVER_KEY','value':'synthetic-fixture-key'})
profile=Path('/opt/data/profiles')/name
assert profile.is_dir() and (profile/'.env').is_file()
"""

CHECK = """
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import urlopen
import json, os, stat, sys
name,peer=sys.argv[1:]
profile=Path('/opt/data/profiles')/name
secret=profile/'.env'
mode=secret.stat()
assert os.getuid()==mode.st_uid and os.getgid()==mode.st_gid
assert stat.S_IMODE(mode.st_mode)==0o600
assert os.access(secret,os.R_OK)
assert not (profile.parent/peer).exists()
assert not Path('/run/secrets/hermes-admin').exists()
assert 'HERMES_DASHBOARD_SESSION_TOKEN' not in os.environ
observed=False
for process in Path('/proc').iterdir():
    if not process.name.isnumeric(): continue
    try: command=(process/'cmdline').read_bytes().split(bytes(1))
    except OSError: continue
    if b'dashboard' in command and b'--no-open' in command: observed=True
assert not observed, 'The worker can see the Dashboard process'
try:
    urlopen('http://127.0.0.1:9119/api/profiles', timeout=4).close()
except HTTPError as error:
    assert error.code in (401,403)
else:
    raise AssertionError('The management API admitted the unauthenticated worker')
print(json.dumps({'profile':name,'uid':mode.st_uid,'gid':mode.st_gid,
    'credential_mode':oct(stat.S_IMODE(mode.st_mode)),
    'own_credential_read':True,'peer_unmounted':True,'admin_file_read_denied':True,
    'management_env_readable':False,'unauthenticated_management_denied':True}))
"""

LIFECYCLE = """
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen
import json, sys, time
profile = sys.argv[1]
root=Path('/run/hermes-service')
assert (root/'.s6-svscan/control').is_fifo(), 'The worker supervisor FIFO is not mounted'
token=Path('/run/secrets/hermes-admin').read_text().strip()
base='http://127.0.0.1:9119'
headers={'X-Hermes-Session-Token':token,'Content-Type':'application/json'}
def configure(path,data=None):
    request=Request(base+path, method='PUT', headers=headers,
                    data=json.dumps(data).encode() if data else None)
    return urlopen(request, timeout=4)
with configure(f'/api/config?profile={profile}', {'config': {
    'gateway': {'standalone': True},
    'model': {'provider': 'custom', 'default': 'fixture'},
    'platforms': {'api_server': {'enabled': True, 'extra': {'host': '127.0.0.1', 'port': 18642}}},
}}) as response:
    assert response.status==200

def settle(desired):
    endpoint=f'/api/gateway/lifecycle?profile={profile}&desired={desired}'
    for _ in range(35):
        with configure(endpoint) as response:
            state=json.load(response)
        assert state['profile']==profile and state['desired']==desired
        if state['settled']: return
        time.sleep(.5)
    raise AssertionError(f'Native s6 did not settle {desired}')

try:
    settle('running')
    for _ in range(30):
        try:
            health=Request(f'http://127.0.0.1:18642/p/{profile}/health/detailed',
                           headers={'Authorization': 'Bearer synthetic-fixture-key'})
            with urlopen(health,timeout=3) as response:
                state=json.load(response)
            if state.get('gateway_state')=='running' and state.get('status')=='ok': break
        except OSError: pass
        time.sleep(.5)
    else: raise AssertionError('Authenticated named gateway did not become ready')
    with urlopen(Request(base+f'/api/status?profile={profile}',headers=headers),timeout=4) as response:
        status=json.load(response)
    assert status['gateway_running'] and status['gateway_state']=='running'
    settle('retired')
    print(json.dumps({'profile':profile,'status':200,'authenticated_gateway_ready':True,
                      'dashboard_running_readback':True,'native_retirement_settled':True}))
except HTTPError as error:
    detail=error.read(512).decode(errors='replace')
    print(json.dumps({'profile':profile,'status':error.code,'detail':detail}))

"""


FOREIGN = """
from pathlib import Path
import os,sys
peer=Path('/opt/data/profiles')/sys.argv[1]/'.env'
assert not os.access(peer,os.R_OK)
try:
    peer.open('rb').close()
except PermissionError:
    pass
else:
    raise AssertionError('A foreign runtime UID could open the profile credential')
"""


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--hermes-image", required=True)
    parser.add_argument("--task-bridge", type=Path, required=True)
    args = parser.parse_args()
    prefix = "native-profile-isolation-" + secrets.token_hex(4)
    with tempfile.TemporaryDirectory() as directory, contextlib.ExitStack() as cleanup:
        root = Path(directory)
        profiles = [("role-one", 11001), ("role-two", 11002)]
        containers = []
        managers = []
        for name, uid in profiles:
            token = root / name
            token.write_text(secrets.token_hex(32))
            token.chmod(0o444)
            env = root / f"{name}.env"
            env.write_text(
                "\n".join(
                    [
                        f"HERMES_PROFILE_IMAGE={args.hermes_image}",
                        f"HERMES_PROFILE_UID={uid}",
                        f"HERMES_PROFILE_GID={uid}",
                        "HERMES_PROFILE_GATEWAY_PORT=18642",
                        f"HERMES_ADMIN_TOKEN_FILE={token}",
                        f"PAPERCLIP_TASK_BRIDGE_DIR={args.task_bridge.resolve().parent}",
                        "",
                    ]
                )
            )
            command = (
                "compose",
                "--env-file",
                str(env),
                "-p",
                f"{prefix}-{name}",
                "-f",
                str(RECIPE / "profile.compose.yml"),
            )
            cleanup.callback(docker, *command, "down", "-v")
            docker(*command, "up", "-d", "--pull", "never")
            container = docker(*command, "ps", "-q", "hermes")
            manager = docker(*command, "ps", "-q", "dashboard")
            docker("exec", manager, PYTHON, "-c", CREATE, name)
            containers.append(container)
            managers.append(manager)
        boundaries = []
        for index, (name, uid) in enumerate(profiles):
            peer, foreign_uid = profiles[1 - index]
            container = containers[index]
            result = json.loads(
                docker(
                    "exec",
                    "--user",
                    f"{uid}:{uid}",
                    container,
                    PYTHON,
                    "-c",
                    CHECK,
                    name,
                    peer,
                )
            )
            docker(
                "exec",
                "--user",
                f"{foreign_uid}:{foreign_uid}",
                container,
                PYTHON,
                "-c",
                FOREIGN,
                name,
            )
            result["foreign_uid_read_denied"] = True
            boundaries.append(result)
            print(json.dumps(result))
        assert all(not row["management_env_readable"] for row in boundaries), (
            "An agent UID can read the Dashboard management credential"
        )
        for manager, (name, _) in zip(managers, profiles, strict=True):
            outcome = json.loads(docker("exec", manager, PYTHON, "-c", LIFECYCLE, name))
            print(json.dumps(outcome))
            assert outcome["status"] == 200, (
                "Native lifecycle rejected the separate Dashboard"
            )


if __name__ == "__main__":
    main()
