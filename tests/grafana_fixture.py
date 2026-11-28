"""Native Grafana fixture helpers; no claim about other components' recovery."""

import base64
import json
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
BEFORE = "grafana/grafana@sha256:74144189b38447facf737dfd0f3906e42e0776212bf575dc3334c3609183adf7"
PYTHON = (
    "python@sha256:5e2bdb1b0d542d5039cffb8181c65930093949194a65c365dfb1b0fe13a4fa5b"
)


def command(*args, stdin_data=None, check=True, timeout=300):
    p = subprocess.run(  # noqa: S603 -- fixed native fixture commands, no candidate command input
        list(args), input=stdin_data, capture_output=True, timeout=timeout
    )
    if check:
        assert p.returncode == 0, p.stderr.decode(errors="replace")
    return p


def save_inventory(inventory, variables):
    inventory.write_text(
        yaml.safe_dump(
            {"all": {"children": {"agent_stack": {"hosts": {"localhost": variables}}}}}
        )
    )


def play_fixture(inventory, name, old=False, check=True):
    args = [
        "ansible-playbook",
        "-i",
        str(inventory),
        str(ROOT / f"ansible/playbooks/{name}.yml"),
    ]
    if old:
        args += [
            "--extra-vars",
            json.dumps(
                {
                    "stack_catalog": {
                        "grafana": {"image": BEFORE, "license": "AGPL-3.0-only"}
                    }
                }
            ),
        ]
    p = command(*args, check=check, timeout=900)
    return p


def compose_fixture(state, identity, *args):
    return command(
        "docker",
        "compose",
        "--project-directory",
        str(state),
        "--project-name",
        identity + "-grafana",
        *args,
    )


def grafana_api(password, path, port=13303, body=None):
    headers = {
        "Authorization": "Basic "
        + base64.b64encode(("owner:" + password).encode()).decode(),
        "Content-Type": "application/json",
    }
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}" + path,
        data=json.dumps(body).encode() if body is not None else None,
        headers=headers,
    )
    with urllib.request.urlopen(request, timeout=10) as response:  # noqa: S310 -- literal loopback HTTP origin; only the fixture port and API path vary
        return json.load(response)


def wait_for_grafana(api, port):
    deadline = time.monotonic() + 120
    while time.monotonic() < deadline:
        try:
            return api("/api/health", port=port)
        except (urllib.error.URLError, OSError, TimeoutError):
            time.sleep(1)
    raise AssertionError("Native Grafana did not become ready")


def restore(target, blob):
    # A trusted native restore operator, not a bot: only a synthetic backup
    # and this disposable named volume are reachable. CHOWN preserves UID472.
    command(
        "docker",
        "run",
        "--rm",
        "--init",
        "--network",
        "none",
        "--read-only",
        "--cap-drop",
        "ALL",
        "--cap-add",
        "CHOWN",
        "--user",
        "0:0",
        "--mount",
        "type=volume,src=" + target + ",dst=/data",
        "--entrypoint",
        "python",
        PYTHON,
        "-I",
        "-c",
        "import os; os.chown('/data',472,472)",
    )
    script = "import sys,pathlib; root=pathlib.Path('/data'); (root/'grafana.db').write_bytes(sys.stdin.buffer.read()); [x.unlink(missing_ok=True) for x in [root/'grafana.db-wal',root/'grafana.db-shm']]"
    command(
        "docker",
        "run",
        "--rm",
        "--init",
        "--interactive",
        "--network",
        "none",
        "--read-only",
        "--cap-drop",
        "ALL",
        "--user",
        "472:472",
        "--mount",
        "type=volume,src=" + target + ",dst=/data",
        "--entrypoint",
        "python",
        PYTHON,
        "-I",
        "-c",
        script,
        stdin_data=blob,
    )


def backup_database(volume):
    script = "import sqlite3,sys; src=sqlite3.connect('file:/data/grafana.db?mode=ro',uri=True); out=sqlite3.connect('/tmp/backup.db'); src.backup(out); out.close(); sys.stdout.buffer.write(open('/tmp/backup.db','rb').read())"
    return command(
        "docker",
        "run",
        "--rm",
        "--init",
        "--network",
        "none",
        "--read-only",
        "--cap-drop",
        "ALL",
        "--user",
        "472:472",
        "--tmpfs",
        "/tmp:rw,nosuid,nodev,mode=1777,size=64m",  # noqa: S108 -- disposable container tmpfs or isolated guest path, never a host credential directory
        "--mount",
        "type=volume,src=" + volume + ",dst=/data,readonly",
        "--entrypoint",
        "python",
        PYTHON,
        "-I",
        "-c",
        script,
    ).stdout
