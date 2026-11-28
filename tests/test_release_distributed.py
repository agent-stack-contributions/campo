"""Native SSH deployment to two real disposable guests, never production inventory."""

import json
import os
import secrets
import shlex
import subprocess
from pathlib import Path
from typing import TypedDict
from uuid import uuid4

import pytest
import yaml

pytestmark = pytest.mark.skipif(
    os.environ.get("RUN_RELEASE_MULTIHOST") != "1",
    reason="requires the two disposable Lima guests from release CI",
)
ROOT = Path(__file__).resolve().parents[1]
HOSTS = {"forgejo": "lima-ci-one", "grafana": "lima-ci-two"}


class ServiceSpec(TypedDict):
    port: int
    health: str


def remote(host, *args, check=True):
    return subprocess.run(  # noqa: S603 -- fixed native fixture commands and argument vectors; no candidate command input
        ["ssh", host, shlex.join(args)],  # noqa: S607 -- native tools resolved from the pinned fixture PATH
        capture_output=True,
        text=True,
        timeout=180,
        check=check,
    )


def play(inventory, name, check=True):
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
    if check:
        assert result.returncode == 0, result.stdout + result.stderr
    return result


def test_native_two_host_deploy_converges_and_failure_is_local(tmp_path):
    ids = [
        remote(host, "cat", "/etc/machine-id").stdout.strip() for host in HOSTS.values()
    ]
    engines = [
        remote(host, "docker", "info", "--format", "{{.ID}}").stdout.strip()
        for host in HOSTS.values()
    ]
    assert len(set(ids)) == 2
    assert all(ids)
    assert len(set(engines)) == 2
    assert all(engines)
    identity = "release-multi-" + uuid4().hex[:8]
    root = "/tmp/" + identity  # noqa: S108 -- disposable container tmpfs or isolated guest path, never a host credential directory
    envs = {}
    for component in HOSTS:
        p = tmp_path / (component + ".env")
        p.write_text(
            "FORGEJO__security__INSTALL_LOCK=true\nFORGEJO__database__DB_TYPE=sqlite3\n"
            if component == "forgejo"
            else "GF_SECURITY_ADMIN_USER=owner\nGF_SECURITY_ADMIN_PASSWORD="
            + secrets.token_hex(24)
            + "\n"
        )
        p.chmod(0o600)
        envs[component] = str(p)
    specs: dict[str, ServiceSpec] = {
        "forgejo": {"port": 13301, "health": "/api/v1/version"},
        "grafana": {"port": 13302, "health": "/api/health"},
    }
    hosts = {}
    for component, host in HOSTS.items():
        port = specs[component]["port"]
        endpoint = f"http://127.0.0.1:{port}"
        hosts[host] = {
            "stack_id": identity,
            "stack_root": root,
            "stack_sensitive": {component: {"env_file": envs[component]}},
            "stack_components": {
                component: {
                    "mode": "managed",
                    "installation": "new",
                    "endpoint": endpoint,
                    "port": port,
                    "health_url": endpoint + specs[component]["health"],
                }
            },
        }
    inventory = tmp_path / "hosts.yml"
    inventory.write_text(
        yaml.safe_dump({"all": {"children": {"agent_stack": {"hosts": hosts}}}})
    )

    def compose(component, *args, check=True):
        return remote(
            HOSTS[component],
            "docker",
            "compose",
            "--project-directory",
            root + "/" + component,
            "--project-name",
            identity + "-" + component,
            *args,
            check=check,
        )

    try:
        play(inventory, "deploy")
        result = play(inventory, "deploy")
        recap = [
            line
            for line in result.stdout.split("PLAY RECAP")[-1].splitlines()
            if "changed=" in line
        ]
        assert len(recap) == 2, result.stdout
        assert all("changed=0" in line for line in recap), result.stdout
        play(inventory, "verify")
        for component, host in HOSTS.items():
            actual = json.loads(
                remote(host, "cat", root + "/" + component + "/release.json").stdout
            )
            assert actual["stack"] == identity
            assert actual["component"] == component
        # A failed service on one guest must be visible and must not stop its peer.
        compose("grafana", "stop")
        failed = play(inventory, "verify", check=False)
        assert failed.returncode != 0
        assert "failed=1" in failed.stdout
        assert (
            remote(
                HOSTS["forgejo"],
                "curl",
                "--fail",
                "--silent",
                "http://127.0.0.1:13301/api/v1/version",
            ).returncode
            == 0
        )
        compose("grafana", "up", "-d", "--wait")
        play(inventory, "verify")
        print(
            json.dumps(
                {
                    "coverage": "two real guest kernels, separate machine and Docker identities, native SSH deployment, zero-change convergence, isolated service failure and recovery",
                    "machine_ids": ids,
                    "docker_daemon_ids": engines,
                    "stack_id": identity,
                }
            )
        )
    finally:
        for component in HOSTS:
            compose(component, "down", "--volumes", check=False)
