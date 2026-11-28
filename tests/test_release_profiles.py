"""Native profile, gateway session and restart continuity without an LLM stub.

This does not claim a real board discussion or a completed scheduled model turn.
Those require an admitted inference backend and have a separate release hold.
"""

import json
import os
import secrets
import urllib.error
import urllib.request
from functools import partial
from pathlib import Path
from uuid import uuid4

import pytest
import yaml

from .profile_fixture import profile_api, run_native, wait_for_gateway

pytestmark = pytest.mark.skipif(
    os.environ.get("RUN_RELEASE_PROFILES") != "1",
    reason="requires the disposable native profile host from release CI",
)
ROOT = Path(__file__).resolve().parents[1]


def test_native_profiles_share_their_own_session_store_and_survive_restart(tmp_path):
    identity = "profile-qualification-" + uuid4().hex[:7]
    root = tmp_path / "state"
    runtime = root / "hermes"
    names = ["operations-lead", "assurance-lead"]
    keys = {name: secrets.token_hex(32) for name in names}
    roles = []
    for i, name in enumerate(names):
        env = tmp_path / (name + ".env")
        env.write_text(
            "API_SERVER_KEY="
            + keys[name]
            + "\nAPI_SERVER_HOST=0.0.0.0\nAPI_SERVER_PORT=8642\n"
        )
        env.chmod(0o600)
        roles.append(
            {
                "profile": name,
                "port": 18501 + i,
                "env_file": str(env),
                "instructions": "You are the "
                + name
                + ". This is a synthetic persistence qualification, no work or inference is authorized.",
                "configuration": {
                    "model": {
                        "provider": "custom",
                        "default": "qualification-no-inference",
                        "base_url": "http://127.0.0.1:9/v1",
                        "api_key": "local",
                    },
                    "platform_toolsets": {
                        "api_server": ["memory", "session_search"],
                        "cli": ["memory", "session_search"],
                    },
                    "memory": {"enabled": True},
                    "sessions": {"auto_prune": False},
                },
            }
        )
    variables = {
        "ansible_connection": "local",
        "stack_id": identity,
        "stack_root": str(root),
        "stack_components": {
            "hermes": {
                "mode": "managed",
                "installation": "new",
                "endpoint": "http://127.0.0.1:18501",
                "roles": roles,
                "uid": os.getuid(),
                "gid": os.getgid(),
            }
        },
    }
    inventory = tmp_path / "hosts.yml"
    inventory.write_text(
        yaml.safe_dump(
            {"all": {"children": {"agent_stack": {"hosts": {"localhost": variables}}}}}
        )
    )

    run = run_native

    def compose(*args):
        return run(
            "docker",
            "compose",
            "--project-directory",
            str(runtime),
            "--project-name",
            identity + "-hermes",
            *args,
        )

    api = partial(profile_api, [keys[name] for name in names])

    ready = partial(wait_for_gateway, api)

    try:
        run(
            "ansible-playbook",
            "-i",
            str(inventory),
            str(ROOT / "ansible/playbooks/deploy.yml"),
        )
        ids = {name: "qualification-" + uuid4().hex for name in names}
        for i, name in enumerate(names):
            ready(i)
            supervisor = compose("exec", "-T", name, "cat", "/proc/1/comm")
            assert supervisor.stdout.strip() == "s6-svscan"
            api(
                i,
                "/api/sessions",
                {"id": ids[name], "title": "Synthetic " + name + " persistence"},
            )
            assert ids[name] in json.dumps(api(i, "/api/sessions"))
            with pytest.raises(urllib.error.HTTPError) as denied:
                api(i, "/api/sessions", key=keys[names[1 - i]])
            assert denied.value.code == 401
            profile = runtime / "roles" / name / "profiles" / name
            marker = "synthetic-private-memory-" + uuid4().hex
            memory = profile / "memories"
            memory.mkdir(exist_ok=True)
            (memory / "MEMORY.md").write_text(marker + "\n")
            roles[i]["marker"] = marker
        compose("restart")
        for i, name in enumerate(names):
            ready(i)
            assert ids[name] in json.dumps(api(i, "/api/sessions"))
            other = names[1 - i]
            assert ids[other] not in json.dumps(api(i, "/api/sessions"))
            result = compose(
                "exec",
                "-T",
                name,
                "/opt/hermes/.venv/bin/hermes",
                "--profile",
                name,
                "sessions",
                "list",
            )
            assert ids[name] in result.stdout
            result = compose(
                "exec",
                "-T",
                name,
                "/opt/hermes/.venv/bin/python",
                "-I",
                "-c",
                "from pathlib import Path; p=Path('/opt/data/profiles/"
                + name
                + "/memories/MEMORY.md'); assert p.read_text().strip()=="
                + repr(roles[i]["marker"])
                + "; assert not Path('/opt/data/profiles/"
                + other
                + "').exists(); assert not Path('/var/run/docker.sock').exists()",
            )
            assert result.returncode == 0
        print(
            json.dumps(
                {
                    "native_profiles": names,
                    "own_gateway_key_denials": True,
                    "gateway_API_and_native_CLI_use_same_sessions": True,
                    "restart_preserved_sessions_and_seeded_memory_files": True,
                    "profile_cross_read_and_Docker_socket_absent": True,
                    "model_turns_executed": 0,
                    "limit": "Gateway API/CLI and persistence only. Desktop GUI, Zulip discussion, scheduled model execution and memory behavior remain unqualified.",
                }
            )
        )
    finally:
        if (runtime / "compose.yaml").exists():
            print(compose("ps", "--all").stdout)
            print(compose("logs", "--no-color", "--tail", "100").stdout)
            compose("down", "--volumes")
