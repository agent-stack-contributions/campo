"""Hermes command approvals for the sandbox's agents."""

import json
from pathlib import Path
from typing import Any

from control_plane.sandbox import hermes_dashboard, managed_models, settings, team
from control_plane.sandbox.services import Api

# Paperclip runs reach Hermes through its API server, where nobody can answer an
# approval prompt. A flagged command waits for approvals.timeout (300 s by default)
# and is then refused, and Hermes tells the agent to stop. The sandbox VM, each
# agent's own container and its scoped credentials limit what an agent can change,
# so the sandbox's agents run unattended. Hermes still refuses its hardline commands.
DEFAULT = "off"
MODES = ("off", "smart", "manual")
FILE = "agent-approvals.json"


def parse(value: object) -> str:
    # YAML reads a bare off as false; Hermes reads it the same way.
    if value is False:
        return "off"
    if value not in MODES:
        raise ValueError("agent_approvals must be off, smart or manual")
    return str(value)


def mode(private: Path) -> str:
    path = private / FILE
    return str(json.loads(path.read_text())["mode"]) if path.is_file() else DEFAULT


def save(private: Path, value: str) -> None:
    settings.atomic_json(private / FILE, {"mode": parse(value)})


def profile_config(config: dict[str, Any], value: str) -> dict[str, Any]:
    config["approvals"] = config.get("approvals", {}) | {"mode": value}
    return config


# The Dashboard of the agent's slot saves the setting. Hermes reads approvals.mode
# from its live configuration, so a running gateway uses it without a restart.


def apply_team(directory: Path, policy: dict[str, Any], api: Api, value: str) -> None:
    """Give new hires and every current teammate the approval mode."""
    profile_config(policy["profileConfig"], value)
    settings.atomic_json(directory / team.POLICY, policy)
    marker = directory / "managed-approvals.json"
    applied = managed_models.read(marker)
    for agent in api.call(f"/api/companies/{policy['companyId']}/agents"):
        adapter = agent.get("adapterConfig") or {}
        if not adapter.get("managedProfile") or agent["lifecycleState"] == "terminated":
            continue
        if applied.get(agent["id"]) == value:
            continue
        if agent["lifecycleState"] != "ready":
            raise RuntimeError(
                f"Wait for {agent['name']}'s managed profile to become ready."
            )
        hermes_dashboard.put_config(
            managed_models.slot_for(directory, agent),
            "paperclip-" + agent["id"],
            {"approvals": {"mode": value}},
        )
        applied[agent["id"]] = value
        settings.atomic_json(marker, applied)
