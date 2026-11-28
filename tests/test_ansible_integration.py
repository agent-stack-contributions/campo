"""Run the actual playbooks on a disposable supported Docker host; no production inventory."""

import os
import re
import secrets
import subprocess
from functools import partial
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
import yaml

from .profile_fixture import profile_api, run_native, wait_for_gateway

pytestmark = pytest.mark.skipif(
    os.environ.get("RUN_NATIVE_STACK_INTEGRATION") != "1",
    reason="requires an isolated Ubuntu 24.04/Debian 12 Docker host",
)
ROOT = Path(__file__).resolve().parents[1]


def play(inventory, name):
    result = subprocess.run(  # noqa: S603 -- fixed native fixture commands and argument vectors; no candidate command input
        [  # noqa: S607 -- native tools resolved from the pinned fixture PATH
            "ansible-playbook",
            "-i",
            str(inventory),
            str(ROOT / f"ansible/playbooks/{name}.yml"),
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=900,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return result.stdout


def test_native_install_converges_and_external_mode_does_not_adopt(tmp_path):
    identity = "qualification-" + uuid4().hex[:8]
    env = tmp_path / "forgejo.env"
    env.write_text(
        "FORGEJO__security__INSTALL_LOCK=true\nFORGEJO__database__DB_TYPE=sqlite3\n"
    )
    env.chmod(0o600)
    grafana = tmp_path / "grafana.env"
    grafana.write_text(
        "GF_SECURITY_ADMIN_USER=owner\nGF_SECURITY_ADMIN_PASSWORD="
        + secrets.token_hex(24)
        + "\n"
    )
    grafana.chmod(0o600)
    state = tmp_path / "managed-state"
    variables: dict[str, Any] = {
        "ansible_connection": "local",
        "stack_id": identity,
        "stack_root": str(state),
        "stack_sensitive": {
            "forgejo": {"env_file": str(env)},
            "grafana": {"env_file": str(grafana)},
        },
        "stack_components": {
            "forgejo": {
                "mode": "managed",
                "installation": "new",
                "endpoint": "http://127.0.0.1:13301",
                "port": 13301,
                "health_url": "http://127.0.0.1:13301/api/v1/version",
            },
            "grafana": {
                "mode": "managed",
                "installation": "new",
                "endpoint": "http://127.0.0.1:13302",
                "port": 13302,
                "health_url": "http://127.0.0.1:13302/api/health",
            },
        },
    }
    inventory = tmp_path / "hosts.yml"

    def save():
        inventory.write_text(
            yaml.safe_dump(
                {
                    "all": {
                        "children": {"agent_stack": {"hosts": {"localhost": variables}}}
                    }
                }
            )
        )

    save()
    try:
        play(inventory, "deploy")
        second = play(inventory, "deploy")
        assert re.search(r"changed=0\s", second), second
        play(inventory, "verify")
        for name in ("forgejo", "grafana"):
            marker = state / name / ".stack-owner"
            assert marker.read_text().strip() == identity
            subprocess.run(  # noqa: S603 -- fixed native fixture commands and argument vectors; no candidate command input
                [  # noqa: S607 -- native tools resolved from the pinned fixture PATH
                    "docker",
                    "compose",
                    "--project-directory",
                    str(state / name),
                    "--project-name",
                    identity + "-" + name,
                    "restart",
                ],
                check=True,
                capture_output=True,
                timeout=120,
            )
        play(inventory, "verify")
        # Switching to external must not touch Compose ownership, state or containers.
        before = {
            name: (state / name / "release.json").read_bytes()
            for name in ("forgejo", "grafana")
        }
        for spec in variables["stack_components"].values():
            spec["mode"] = "external"
        save()
        assert re.search(r"changed=0\s", play(inventory, "deploy"))
        assert all(
            (state / name / "release.json").read_bytes() == data
            for name, data in before.items()
        )
        # A different stack cannot take ownership of the same directory.
        variables["stack_components"]["forgejo"]["mode"] = "managed"
        variables["stack_id"] = "foreign-stack"
        save()
        denied = subprocess.run(  # noqa: S603 -- fixed native fixture commands and argument vectors; no candidate command input
            [  # noqa: S607 -- native tools resolved from the pinned fixture PATH
                "ansible-playbook",
                "-i",
                str(inventory),
                str(ROOT / "ansible/playbooks/deploy.yml"),
            ],
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=120,
        )
        assert denied.returncode != 0
        assert "different stack" in denied.stdout
    finally:
        for name in ("forgejo", "grafana"):
            if (state / name / "compose.yaml").exists():
                subprocess.run(  # noqa: S603 -- fixed native fixture commands and argument vectors; no candidate command input
                    [  # noqa: S607 -- native tools resolved from the pinned fixture PATH
                        "docker",
                        "compose",
                        "--project-directory",
                        str(state / name),
                        "--project-name",
                        identity + "-" + name,
                        "down",
                        "--volumes",
                    ],
                    capture_output=True,
                    timeout=120,
                )


def test_non_root_gateway_can_read_its_operator_created_profile(tmp_path):
    uid, gid = os.getuid(), os.getgid()
    assert uid > 0, "Use a non-root disposable controller for this regression"
    assert gid > 0, "Use a non-root disposable controller for this regression"
    identity = "hermes-permission-" + uuid4().hex[:8]
    name = "synthetic-role"
    state = tmp_path / "state"
    env = tmp_path / "role.env"
    key = secrets.token_hex(32)
    env.write_text(
        f"API_SERVER_KEY={key}\nAPI_SERVER_HOST=0.0.0.0\nAPI_SERVER_PORT=8642\n"
    )
    env.chmod(0o600)
    variables = {
        "ansible_connection": "local",
        "stack_id": identity,
        "stack_root": str(state),
        "stack_components": {
            "hermes": {
                "mode": "managed",
                "installation": "new",
                "endpoint": "http://127.0.0.1:18501",
                "uid": uid,
                "gid": gid,
                "roles": [
                    {
                        "profile": name,
                        "port": 18501,
                        "env_file": str(env),
                        "instructions": "Synthetic permission qualification.",
                        "configuration": {"model": {"default": "synthetic-fixture"}},
                    }
                ],
            }
        },
    }
    inventory = tmp_path / "hosts.yml"
    inventory.write_text(
        yaml.safe_dump(
            {"all": {"children": {"agent_stack": {"hosts": {"localhost": variables}}}}}
        )
    )
    compose = (
        "docker",
        "compose",
        "--project-directory",
        str(state / "hermes"),
        "--project-name",
        identity + "-hermes",
    )
    try:
        play(inventory, "deploy")
        wait_for_gateway(partial(profile_api, [key]), 0)
        # The native s6 supervisor starts as root and drops the Hermes process.
        sockets = run_native(
            *compose, "exec", "-T", name, "cat", "/proc/net/tcp", "/proc/net/tcp6"
        )
        listener_owners = {
            int(row[7])
            for line in sockets.stdout.splitlines()
            if (row := line.split())[1].endswith(f":{8642:04X}") and row[3] == "0A"
        }
        assert listener_owners == {uid}

        profile = f"/opt/data/profiles/{name}/config.yaml"
        wrong_user = "1000:1000" if uid != 1000 else "1001:1001"
        denied = run_native(
            *compose,
            "exec",
            "-T",
            "--user",
            wrong_user,
            name,
            "cat",
            profile,
            check=False,
        )
        assert denied.returncode != 0
        assert "Permission denied" in denied.stderr
        allowed = run_native(
            *compose, "exec", "-T", "--user", f"{uid}:{gid}", name, "cat", profile
        )
        assert yaml.safe_load(allowed.stdout)["model"]["default"] == "synthetic-fixture"
    finally:
        if (state / "hermes/compose.yaml").exists():
            run_native(*compose, "down", "--volumes")
