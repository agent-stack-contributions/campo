"""Seed the sandbox through its native Paperclip, Hermes and Forgejo APIs."""

import json
from pathlib import Path
from typing import Any

from campo_app.sandbox import settings, staffing, team
from campo_app.sandbox.services import Api

SEED = "organization.json"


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


def peer_spec(peer: dict[str, Any]) -> dict[str, Any]:
    """A seeded peer as a hire request in the shared staffing shape.

    Give the peer a `reports_to` (a Paperclip agent id) to choose its manager,
    the way `staff add --reports-to` does; leave it out and Paperclip places it.
    """
    spec: dict[str, Any] = {
        "identity": peer["id"],
        "role": peer.get("role", staffing.PEER_ROLE),
        "name": peer["name"],
        "reports_to": peer.get("reports_to"),
    }
    if peer.get("instructions") is not None:
        spec["instructions"] = peer["instructions"]
    if "can_hire" in peer:
        spec["permissions"] = {
            "canCreateAgents": bool(peer["can_hire"]),
            "canAssignTasks": True,
        }
    for key in ("seniority", "model", "access"):
        if peer.get(key) is not None:
            spec[key] = peer[key]
    return spec


def native_peer(
    api: Api, company: str, peer: dict[str, Any], directory: Path | None = None
) -> dict[str, Any]:
    """Seed one peer through the shared staffing path."""
    return staffing.hire(api, company, peer_spec(peer), directory=directory)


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
        agent = native_peer(api, policy["companyId"], peer, directory)
        staffing.settle(api, directory, agent, peer_spec(peer))
        complete[peer["id"]] = agent["id"]
        settings.atomic_json(applied, complete)
        print(f"Seeded {peer['name']} with a managed Hermes profile.")
    if not peers:
        settings.atomic_json(applied, complete)
