"""Optional full native Paperclip/Zulip installation on a disposable supported host."""

import os
import secrets
import subprocess
from pathlib import Path
from uuid import uuid4

import pytest
import yaml

pytestmark = pytest.mark.skipif(
    os.environ.get("RUN_CORE_STACK_INTEGRATION") != "1",
    reason="requires a disposable supported host and upstream image builds",
)
ROOT = Path(__file__).resolve().parents[1]


def test_core_native_services_install_and_converge(tmp_path):
    identity = "core-qualification-" + uuid4().hex[:7]
    password = secrets.token_hex(24)
    env = tmp_path / "paperclip.env"
    env.write_text(
        "BETTER_AUTH_SECRET="
        + secrets.token_hex(32)
        + "\nPAPERCLIP_DB_PASSWORD="
        + password
        + "\nPAPERCLIP_DATABASE_URL=postgres://paperclip:"
        + password
        + "@db:5432/paperclip\n"
    )
    env.chmod(0o600)
    directory = tmp_path / "zulip-secrets"
    directory.mkdir(mode=0o700)
    for name in (
        "postgres_password",
        "memcached_password",
        "rabbitmq_password",
        "redis_password",
        "secret_key",
        "email_password",
    ):
        path = directory / name
        path.write_text(secrets.token_hex(32))
        path.chmod(0o600)
    variables = {
        "ansible_connection": "local",
        "stack_id": identity,
        "stack_root": str(tmp_path / "state"),
        "stack_sensitive": {
            "paperclip": {"env_file": str(env)},
            "zulip": {"secret_directory": str(directory)},
        },
        "stack_components": {
            "paperclip": {
                "mode": "managed",
                "installation": "new",
                "endpoint": "http://127.0.0.1:14300",
                "port": 14300,
                "health_url": "http://127.0.0.1:14300/api/health",
                "start_timeout": 900,
            },
            "zulip": {
                "mode": "managed",
                "installation": "new",
                "endpoint": "https://chat.example.org",
                "port": 14443,
                "hostname": "chat.example.org",
                "administrator": "owner@example.org",
                "email_host": "mail.invalid",
                "start_timeout": 900,
            },
        },
    }
    inventory = tmp_path / "hosts.yml"
    inventory.write_text(
        yaml.safe_dump(
            {"all": {"children": {"agent_stack": {"hosts": {"localhost": variables}}}}}
        )
    )
    try:
        for _ in range(2):
            result = subprocess.run(  # noqa: S603 -- fixed native fixture commands and argument vectors; no candidate command input
                [  # noqa: S607 -- native tools resolved from the pinned fixture PATH
                    "ansible-playbook",
                    "-i",
                    str(inventory),
                    str(ROOT / "ansible/playbooks/deploy.yml"),
                ],
                cwd=ROOT,
                capture_output=True,
                text=True,
                timeout=1800,
            )
            assert result.returncode == 0, result.stdout + result.stderr
        result = subprocess.run(  # noqa: S603 -- fixed native fixture commands and argument vectors; no candidate command input
            [  # noqa: S607 -- native tools resolved from the pinned fixture PATH
                "ansible-playbook",
                "-i",
                str(inventory),
                str(ROOT / "ansible/playbooks/verify.yml"),
            ],
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=180,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        # TLS is self-signed only at this loopback test endpoint. Production probes retain verification.
        probe = subprocess.run(
            [  # noqa: S607 -- native tools resolved from the pinned fixture PATH
                "curl",
                "--insecure",
                "--fail",
                "--silent",
                "--show-error",
                "--header",
                "Host: chat.example.org",
                "https://127.0.0.1:14443/api/v1/server_settings",
            ],
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert probe.returncode == 0, probe.stderr
        assert '"result":"success"' in probe.stdout.replace(" ", "")
    finally:
        # This environment contains only synthetic credentials. Redact them before
        # exposing native startup diagnostics; never dump container environments.
        redactions = [password, *[p.read_text() for p in directory.iterdir()]]
        redactions.extend(
            line.split("=", 1)[1]
            for line in env.read_text().splitlines()
            if "=" in line
        )
        for name in ("paperclip", "zulip"):
            listing = subprocess.run(  # noqa: S603 -- fixed native fixture commands and argument vectors; no candidate command input
                [  # noqa: S607 -- native tools resolved from the pinned fixture PATH
                    "docker",
                    "ps",
                    "-aq",
                    "--filter",
                    "label=com.docker.compose.project=" + identity + "-" + name,
                ],
                capture_output=True,
                text=True,
                timeout=30,
            )
            for container in listing.stdout.splitlines():
                logs = subprocess.run(  # noqa: S603 -- fixed native fixture commands and argument vectors; no candidate command input
                    ["docker", "logs", "--tail", "60", container],  # noqa: S607 -- native tools resolved from the pinned fixture PATH
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                message = (logs.stdout + logs.stderr)[-12000:]
                for secret in redactions:
                    if secret:
                        message = message.replace(secret, "REDACTED-SYNTHETIC")
                print("native fixture diagnostics", name, container, message)
        for name in ("paperclip", "zulip"):
            state = tmp_path / "state" / name
            if (state / "compose.yaml").exists():
                upstream = (
                    "upstream/docker/docker-compose.yml"
                    if name == "paperclip"
                    else "upstream/compose.yaml"
                )
                subprocess.run(  # noqa: S603 -- fixed native fixture commands and argument vectors; no candidate command input
                    [  # noqa: S607 -- native tools resolved from the pinned fixture PATH
                        "docker",
                        "compose",
                        "--project-directory",
                        str(state),
                        "--project-name",
                        identity + "-" + name,
                        "-f",
                        str(state / upstream),
                        "-f",
                        str(state / "compose.yaml"),
                        "down",
                        "--volumes",
                    ],
                    capture_output=True,
                    timeout=120,
                )
