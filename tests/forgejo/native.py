"""Fixture-only clients. Production policy uses Ansible's native URI module."""

import base64
import json
import os
import subprocess
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[2]


def command(arguments, **kwargs):
    result = subprocess.run(  # noqa: S603 -- synthetic fixture commands, never model-supplied input
        arguments, capture_output=True, text=True, timeout=120, **kwargs
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return result.stdout.strip()


@dataclass
class Forge:
    """One private disposable instance; its synthetic tokens never enter reports."""

    name: str
    origin: str
    root: Path
    tokens: dict[str, str] = field(default_factory=dict, repr=False)
    passwords: dict[str, str] = field(default_factory=dict, repr=False)
    events: list[dict[str, Any]] = field(default_factory=list)

    def api(self, actor, method, path, data=None):
        request = urllib.request.Request(  # noqa: S310 -- origin comes only from loopback fixture binding
            self.origin + "/api/v1" + path,
            data=json.dumps(data).encode() if data is not None else None,
            headers={
                "Authorization": "token " + self.tokens[actor],
                "Content-Type": "application/json",
            },
            method=method,
        )
        try:
            with urllib.request.urlopen(request, timeout=15) as response:  # noqa: S310 -- loopback only
                status, raw = response.status, response.read()
        except urllib.error.HTTPError as error:
            status, raw = error.code, error.read()
        try:
            value = json.loads(raw) if raw else None
        except ValueError:
            value = {"message": raw.decode(errors="replace")[:2000]}
        self.events.append(
            {"actor": actor, "method": method, "path": path, "status": status}
        )
        return status, value

    def wait(self):
        for _ in range(90):
            try:
                with urllib.request.urlopen(  # noqa: S310 -- disposable loopback health endpoint
                    self.origin + "/api/v1/version", timeout=2
                ) as response:
                    return json.load(response)
            except (OSError, ValueError):
                time.sleep(1)
        raise AssertionError("Disposable Forgejo failed readiness")

    def policy(self, repository_options=None, *, verbose=False):
        token_file = self.root / "operator-token"
        token_file.write_text(self.tokens["owner"])
        token_file.chmod(0o600)
        variables: dict[str, Any] = {
            "ansible_connection": "local",
            "stack_forgejo_policy_admitted": True,
            "stack_forgejo_origin": self.origin,
            "stack_forgejo_operator_token_file": str(token_file),
            "stack_forgejo_repositories": [
                {
                    "owner": "sample-studio",
                    "name": "example-project",
                    "authors": ["fixture-author"],
                    "reviewers": ["fixture-reviewer"],
                    "execution_verifier": "fixture-verifier",
                    "mergers": ["fixture-merger"],
                    "status_checks": ["qualification/tests"],
                }
            ],
        }
        variables["stack_forgejo_repositories"][0].update(repository_options or {})
        inventory = self.root / "hosts.yml"
        inventory.write_text(
            yaml.safe_dump(
                {
                    "all": {
                        "children": {"agent_stack": {"hosts": {"localhost": variables}}}
                    }
                }
            )
        )
        return command(
            [
                "ansible-playbook",
                *(["-vvv"] if verbose else []),
                "-i",
                str(inventory),
                "components/git-host/forgejo/deploy/forgejo-policy.yml",
            ],
            cwd=ROOT,
        )

    def git(self, actor, *arguments, cwd=None, allow_failure=False):
        environment = {
            **os.environ,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_COUNT": "2",
            "GIT_CONFIG_KEY_0": "http.extraHeader",
            "GIT_CONFIG_VALUE_0": "Authorization: Basic "
            + base64.b64encode(
                ("fixture-" + actor + ":" + self.tokens[actor]).encode()
            ).decode(),
            "GIT_CONFIG_KEY_1": "credential.helper",
            "GIT_CONFIG_VALUE_1": "",
            "GIT_TERMINAL_PROMPT": "0",
        }
        result = subprocess.run(  # noqa: S603 -- fixed real Git requests to the disposable origin
            ["git", *arguments],  # noqa: S607 -- native Git from qualification PATH
            cwd=cwd,
            env=environment,
            capture_output=True,
            text=True,
            timeout=60,
        )
        if not allow_failure:
            assert result.returncode == 0, result.stderr
        return result
