"""Seed the sandbox through its native Paperclip, Hermes and Forgejo APIs."""

import json
import subprocess
from pathlib import Path
from typing import Any

from campo_app.sandbox import managed_models, paperclip_cli, settings, team
from campo_app.sandbox.services import GATEWAY_DEFAULTS, Api, container, docker, wait

SEED = "organization.json"
KEY_NAME = "Campo organization seed"
MANAGER_BRIEF = f"""Use your own PAPERCLIP_API_KEY and PAPERCLIP_API_URL for Paperclip
work. Send X-Paperclip-Run-Id from the current run on writes. Report your
own task with the reporting tool. If you have hiring permission, use the
native agent-hires endpoint for your company with adapterType hermes_gateway
and adapterConfig {{"managedProfile": true}}. Keep all work inside your grants.
Use your project workspace URL and branch to start your own checkout.
The Paperclip CLI is available at {paperclip_cli.COMMAND}. Set PAPERCLIP_RUN_ID
to the current run ID when using it from a Paperclip assignment.
Use CAMPO_VAULT, when set, to share decisions and handoffs with your teammates.
"""

CONFIGURE_PROFILE = """
const fs = require("node:fs");
const { slot, profile, instructions, token } = JSON.parse(fs.readFileSync(0, "utf8"));
const auth = fs.readFileSync(slot.adminTokenFile, "utf8").trim();
async function put(path, body) {
    const response = await fetch(new URL(path, slot.adminUrl), {
        method: "PUT", redirect: "error", signal: AbortSignal.timeout(8000),
        headers: { "X-Hermes-Session-Token": auth, "Content-Type": "application/json" },
        body: JSON.stringify(body),
    });
    await response.body?.cancel();
    if (!response.ok) throw Error(`Hermes profile setup returned HTTP ${response.status}`);
}
(async () => {
    await put(`/api/profiles/${profile}/soul`, { content: instructions });
    if (token) await put("/api/env", { profile, key: "PAPERCLIP_API_KEY", value: token });
})().catch(() => { process.exitCode = 1; });
"""


def save(directory: Path, seed: dict[str, Any]) -> None:
    settings.atomic_json(directory / SEED, seed)


def coordinator_instructions(directory: Path, default: str) -> str:
    source = directory / SEED
    if not source.is_file():
        return default
    lead: str = json.loads(source.read_text())["lead_instructions"]
    return lead.strip() + "\n\n" + default


def protect(
    forge: Api, repository: str, *, owner: str = "owner", preserve: bool = False
) -> None:
    """Restrict merging to the owner.

    Restrict merging to the owner.

    A `preserve` repository keeps any allowlist the operator already set, so
    enrolling or admitting does not silently revert an Owner-chosen merger.
    Otherwise the owner becomes the only allowed merger.
    """
    path = f"/api/v1/repos/{team.ORGANIZATION}/{repository}/branch_protections/main"
    expected = {
        "enable_merge_whitelist": True,
        "merge_whitelist_usernames": [owner],
        "merge_whitelist_teams": [],
    }
    current = merge_rules(forge, path)
    if current == expected:
        return
    if (
        preserve
        and current["enable_merge_whitelist"]
        and (current["merge_whitelist_usernames"] or current["merge_whitelist_teams"])
    ):
        return
    forge.call(path, expected, method="PATCH")
    if merge_rules(forge, path) != expected:
        raise RuntimeError("The sandbox merge allowlist did not take effect.")


def merge_rules(forge: Api, path: str) -> dict[str, Any]:
    rules = forge.object(path)
    return {
        "enable_merge_whitelist": rules.get("enable_merge_whitelist"),
        "merge_whitelist_usernames": rules.get("merge_whitelist_usernames") or [],
        "merge_whitelist_teams": rules.get("merge_whitelist_teams") or [],
    }


def native_peer(api: Api, company: str, peer: dict[str, Any]) -> dict[str, Any]:
    path = f"/api/companies/{company}/agents"
    marker = {"campoSeedRole": peer["id"]}
    agents: list[dict[str, Any]] = api.call(path)
    owned = [
        row
        for row in agents
        if (row.get("metadata") or {}).get("campoSeedRole") == peer["id"]
    ]
    if len(owned) > 1:
        raise RuntimeError("The sandbox peer marker matches more than one agent.")
    if owned:
        return owned[0]
    if any(row["name"].casefold() == peer["name"].casefold() for row in agents):
        raise RuntimeError("An existing agent uses the sandbox peer's name.")
    defaults = json.loads(GATEWAY_DEFAULTS.read_text())
    created: dict[str, Any] = api.call(
        path,
        {
            "name": peer["name"],
            "title": peer["name"],
            "role": "general",
            "reportsTo": None,
            "metadata": marker,
            "adapterType": "hermes_gateway",
            "adapterConfig": {
                "managedProfile": True,
                "sessionKeyStrategy": "run",
                "timeoutSec": defaults["stack_hermes_gateway_timeout_seconds"],
            },
            "runtimeConfig": {
                "heartbeat": {
                    "enabled": True,
                    "intervalSec": 0,
                    "wakeOnAssignment": True,
                },
            },
        },
    )
    return created


def configure_peer(
    api: Api, directory: Path, agent: dict[str, Any], peer: dict[str, Any]
) -> None:
    path = f"/api/agents/{agent['id']}"
    row = wait(
        "Hermes readiness for " + peer["name"],
        lambda: api.object(path),
        lambda current: current["lifecycleState"] in ("ready", "terminated")
        or bool(current.get("lifecycleError")),
    )
    if row["lifecycleState"] != "ready":
        raise RuntimeError(
            f"{peer['name']} did not settle. Check its Paperclip lifecycle."
        )
    profile = "paperclip-" + row["id"]
    config = row["adapterConfig"]
    slots = team.entries(directory, team.POLICY) + team.entries(
        directory, team.REGISTRY
    )
    slot = next(
        (
            item
            for item in slots
            if config.get("expectedProfile") == profile
            and config.get("apiBaseUrl")
            == f"http://127.0.0.1:{item['port']}/p/{profile}"
        ),
        None,
    )
    if slot is None:
        raise RuntimeError("The sandbox peer has no matching managed Hermes profile.")
    for key in api.call(path + "/keys"):
        if key["name"] == KEY_NAME and key["revokedAt"] is None:
            api.call(f"{path}/keys/{key['id']}", method="DELETE")
    issued = api.call(path + "/keys", {"name": KEY_NAME})
    try:
        docker(
            "exec",
            "-i",
            container("paperclip", "server"),
            "node",
            "-e",
            CONFIGURE_PROFILE,
            data=json.dumps(
                {
                    "slot": slot,
                    "profile": profile,
                    "token": issued["token"],
                    "instructions": peer["instructions"].strip()
                    + "\n\n"
                    + MANAGER_BRIEF,
                }
            ),
        )
    except (OSError, RuntimeError, subprocess.SubprocessError):
        api.call(f"{path}/keys/{issued['id']}", method="DELETE")
        raise
    managed_models.apply_peer(directory, row, peer["id"])
    api.call(
        path + "/permissions",
        {"canCreateAgents": peer["can_hire"], "canAssignTasks": True},
        method="PATCH",
    )


def enroll(directory: Path, forge: Api, repository: str) -> None:
    source = directory / SEED
    if not source.is_file():
        return
    applied = directory / "organization-seeded.json"
    complete = json.loads(applied.read_text()) if applied.is_file() else {}
    peers = json.loads(source.read_text())["peers"]
    if applied.is_file() and all(peer["id"] in complete for peer in peers):
        return
    protect(forge, repository)
    policy = json.loads((directory / team.POLICY).read_text())
    api = team.paperclip_owner(directory, policy)
    for peer in peers:
        if peer["id"] in complete:
            continue
        print(f"Setting up {peer['name']}'s Hermes profile...", flush=True)
        agent = native_peer(api, policy["companyId"], peer)
        configure_peer(api, directory, agent, peer)
        complete[peer["id"]] = agent["id"]
        settings.atomic_json(applied, complete)
        print(f"Seeded {peer['name']} with a managed Hermes profile.")
    if not peers:
        settings.atomic_json(applied, complete)
