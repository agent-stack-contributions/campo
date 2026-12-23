"""Check that ready teammates' Hermes profiles use their Paperclip model routes."""

import json
import subprocess
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from control_plane.sandbox import (
    doctor_worker,
    hermes_dashboard,
    managed_models,
    models,
    staffing,
)
from control_plane.sandbox.doctor_result import Result
from control_plane.sandbox.services import docker

# Read the actual saved file, not Hermes defaults or the digest of the last apply.
# Only field names leave the worker: config.yaml can contain credentials.
# Hermes bundles ruamel.yaml (not PyYAML) in /opt/hermes/.venv.
COMPARE_CONFIG = """
import json, sys
try:
    from ruamel.yaml import YAML
    def load_yaml(file):
        return YAML(typ="safe").load(file)
except ModuleNotFoundError:
    import yaml
    def load_yaml(file):
        return yaml.safe_load(file)

with open(sys.argv[1]) as file:
    config = load_yaml(file)
if not isinstance(config, dict):
    raise SystemExit(1)

def value(path):
    node = config
    for key in path.split("."):
        node = node.get(key) if isinstance(node, dict) else None
    return node

expected = json.load(sys.stdin)
print(json.dumps([path for path, target in expected.items() if (value(path) or None) != target]))
"""


def model_fields(route: dict[str, Any]) -> dict[str, Any]:
    rendered = models.render({}, route, None, guest=True)
    primary = rendered["model"]
    fields = {
        "model.default": primary["default"],
        "model.provider": primary["provider"],
        "model.base_url": primary.get("base_url"),
        "agent.reasoning_effort": rendered["agent"].get("reasoning_effort"),
    }
    if primary["provider"] == models.PROVIDER:
        fields[f"providers.{models.PROVIDER}.api"] = rendered["providers"][
            models.PROVIDER
        ]["api"]
    elif primary["provider"] == models.CLAUDE_PROVIDER:
        settings = rendered["plugins"]["entries"][models.CLAUDE_PROVIDER]["settings"]
        fields[f"plugins.entries.{models.CLAUDE_PROVIDER}.settings.upstream_proxy"] = (
            settings["upstream_proxy"]
        )
    return fields


def config_differences(
    slot: dict[str, Any], agent: dict[str, Any], route: dict[str, Any]
) -> list[str]:
    fields = model_fields(route)
    output = docker(
        "exec",
        "-i",
        hermes_dashboard.slot_container(slot),
        "/opt/hermes/.venv/bin/python",
        "-c",
        COMPARE_CONFIG,
        f"/opt/data/profiles/paperclip-{agent['id']}/config.yaml",
        data=json.dumps(fields),
    )
    changed = json.loads(output)
    if not isinstance(changed, list) or any(
        not isinstance(field, str) or field not in fields for field in changed
    ):
        raise ValueError("Invalid model comparison output.")
    return changed


def model_results(directory: Path, agents: Sequence[dict[str, Any]]) -> list[Result]:
    routes = managed_models.read(directory.parent / "model-routes.json")
    names = managed_models.read(directory.parent / "model-route-names.json")
    seeds = managed_models.seeded_identities(directory)
    declared = staffing.declared_roles(
        managed_models.read(directory / "organization.json")
    )
    results = []
    for agent in agents:
        if managed_models.is_managed(agent) and agent.get("lifecycleState") == "ready":
            identity = managed_models.seeded_identity(agent, seeds)
            role = declared.get(identity, staffing.PEER_ROLE) if identity else None
            results.append(
                model_result(directory, agent, routes, names, (identity, role))
            )
    return results


def model_result(
    directory: Path,
    agent: dict[str, Any],
    routes: dict[str, Any],
    names: dict[str, Any],
    seeded: tuple[str | None, str | None],
) -> Result:
    subject = f"model for {agent['name']} ({agent['id']})"
    try:
        key = managed_models.route_for(agent, routes, *seeded, names) or "default"
    except RuntimeError as error:
        return Result("hermes", subject, False, str(error))
    route = routes.get(key)
    if route is None:
        return Result(
            "hermes",
            subject,
            False,
            "no saved default model route",
            "Apply the sandbox configuration.",
        )
    try:
        slot = managed_models.slot_for(directory, agent)
        with doctor_worker.checking(
            directory.parent, int(hermes_dashboard.slot_uid(slot))
        ) as reason:
            if reason:
                return doctor_worker.unavailable("hermes", subject, reason)
            changed = config_differences(slot, agent, route)
    except (OSError, KeyError, RuntimeError, ValueError, subprocess.SubprocessError):
        return Result(
            "hermes",
            subject,
            False,
            "could not read model settings from config.yaml",
            "Check that the managed Hermes worker is running and its profile config.yaml is readable.",
        )
    alias = staffing.model_of(agent) or key
    expected = f"{route['name']} (route {alias})"
    if changed:
        return Result(
            "hermes",
            subject,
            False,
            f"config.yaml differs from {expected}: {', '.join(changed)}",
            "Apply the sandbox configuration. If it still differs, restore the model in the Hermes profile and run doctor again.",
        )
    return Result("hermes", subject, True, expected)
