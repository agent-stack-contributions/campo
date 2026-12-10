"""Fresh native service with synthetic identities, destroyed after qualification."""

import json
import os
import secrets
from pathlib import Path
from uuid import uuid4

import pytest
import yaml

from .native import ROOT, Forge, command


@pytest.fixture
def forge(tmp_path, request):
    if os.environ.get("RUN_NATIVE_STACK_INTEGRATION") != "1":
        pytest.skip(
            "requires a disposable Docker host; executed by native-installation"
        )
    catalog = yaml.safe_load((ROOT / "config/catalog/components.yml").read_text())
    name = "native-forgejo-" + uuid4().hex[:8]
    options = getattr(request, "param", {})
    command(["docker", "network", "create", name])
    try:
        command(
            [
                "docker",
                "run",
                "-d",
                "--name",
                name,
                "--network",
                name,
                "--label",
                "agent-stack.qualification=native-delivery",
                "-p",
                "127.0.0.1::3000",
                "-e",
                "FORGEJO__security__INSTALL_LOCK=true",
                "-e",
                "FORGEJO__database__DB_TYPE=sqlite3",
                "-e",
                "FORGEJO__service__DISABLE_REGISTRATION=true",
                *(
                    [
                        "-e",
                        "FORGEJO__actions__ENABLED=true",
                        "-e",
                        "FORGEJO__actions__LOG_COMPRESSION=none",
                        "-e",
                        "FORGEJO__server__ROOT_URL=http://" + name + ":3000/",
                    ]
                    if options.get("actions")
                    else []
                ),
                *(
                    [
                        "-e",
                        "FORGEJO__api__MAX_RESPONSE_ITEMS=" + str(options["page_cap"]),
                    ]
                    if "page_cap" in options
                    else []
                ),
                catalog["stack_catalog"]["forgejo"]["image"],
            ]
        )
        port = command(["docker", "port", name, "3000/tcp"]).rsplit(":", 1)[1]
        fixture = Forge(name, "http://127.0.0.1:" + port, tmp_path)
        fixture.events.append({"version": fixture.wait()})
        for role in ("owner", "author", "reviewer", "verifier", "merger", "outsider"):
            fixture.passwords[role] = secrets.token_hex(24)
            command(
                [
                    "docker",
                    "exec",
                    name,
                    "forgejo",
                    "admin",
                    "user",
                    "create",
                    "--username",
                    "fixture-" + role,
                    "--password",
                    fixture.passwords[role],
                    "--email",
                    role + "@example.org",
                    "--must-change-password=false",
                    *(["--admin"] if role == "owner" else []),
                ]
            )
            token = command(
                [
                    "docker",
                    "exec",
                    name,
                    "forgejo",
                    "admin",
                    "user",
                    "generate-access-token",
                    "--username",
                    "fixture-" + role,
                    "--token-name",
                    "qualification",
                    "--scopes",
                    "all",
                    "--raw",
                ]
            ).splitlines()[-1]
            fixture.tokens[role] = token
        assert (
            fixture.api(
                "owner",
                "POST",
                "/orgs",
                {"username": "sample-studio", "visibility": "private"},
            )[0]
            == 201
        )
        for repository in ("example-project", "unrelated-project"):
            assert (
                fixture.api(
                    "owner",
                    "POST",
                    "/orgs/sample-studio/repos",
                    {
                        "name": repository,
                        "private": True,
                        "auto_init": True,
                        "default_branch": "main",
                    },
                )[0]
                == 201
            )
        yield fixture
    finally:
        if "fixture" in locals():
            fixture.events.append(
                {
                    "case": "native-server-log",
                    "output": command(["docker", "logs", name]),
                }
            )
            report = os.environ.get("FORGEJO_QUALIFICATION_REPORT")
            if report:
                target = Path(report)
                previous = json.loads(target.read_text()) if target.exists() else []
                target.write_text(
                    json.dumps(previous + fixture.events, indent=2) + "\n"
                )
        command(["docker", "rm", "-fv", name])
        command(["docker", "network", "rm", name])
