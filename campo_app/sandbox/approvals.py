"""Hermes command approvals for the sandbox's agents."""

import json
from pathlib import Path
from typing import Any

from campo_app.sandbox import managed_models, settings, team
from campo_app.sandbox.services import Api, container, docker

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
UPDATE = """
const fs = require("node:fs");
const {slot, profile, mode} = JSON.parse(fs.readFileSync(0, "utf8"));
const auth = fs.readFileSync(slot.adminTokenFile, "utf8").trim();
(async () => {
    const response = await fetch(new URL("/api/config?profile=" + encodeURIComponent(profile), slot.adminUrl), {
        method: "PUT", redirect: "error", signal: AbortSignal.timeout(6000),
        headers: {"X-Hermes-Session-Token": auth, "Content-Type": "application/json"},
        body: JSON.stringify({config: {approvals: {mode}}}),
    });
    await response.body?.cancel();
    if (!response.ok) throw Error("PUT /api/config returned HTTP " + response.status);
})().catch(error => { console.error(error.message); process.exitCode = 1; });
"""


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
        request = {
            "slot": managed_models.slot_for(directory, agent),
            "profile": "paperclip-" + agent["id"],
            "mode": value,
        }
        docker(
            "exec",
            "-i",
            container("paperclip", "server"),
            "node",
            "-e",
            UPDATE,
            data=json.dumps(request),
            reason=True,
        )
        applied[agent["id"]] = value
        settings.atomic_json(marker, applied)
