"""Seed the sandbox through its native Paperclip, Hermes and Forgejo APIs."""

import json
from pathlib import Path
from typing import Any

from control_plane.sandbox import settings, staffing, team
from control_plane.sandbox.services import Api

# The merge account `delivery.autonomous_merge` adds; see `sandbox.merger`.
MERGER = "campo-merge"
SEED = "organization.json"
PEER_OPTIONS = ("access", "seniority", "model")


def save(directory: Path, seed: dict[str, Any]) -> None:
    settings.atomic_json(directory / SEED, seed)


def coordinator_instructions(directory: Path, default: str) -> str:
    source = directory / SEED
    if not source.is_file():
        return default
    lead: str = json.loads(source.read_text())["lead_instructions"]
    return lead.strip() + "\n\n" + default


def merger_login(private: Path) -> str:
    """`campo-merge` while its token stands in `private`, else \"\": off means no login."""
    return MERGER if (private / "delivery" / "merge.token").is_file() else ""


def protect(
    forge: Api,
    repository: str,
    *,
    owner: str = "owner",
    preserve: bool = False,
    merger: str = "",
) -> None:
    """Restrict merging to the owner, and to `merger` when autonomous merge is on.

    A `preserve` repository keeps any allowlist the operator already set, so
    enrolling or admitting does not silently revert an Owner-chosen merger. Only the
    merger itself is reconciled there: added when given, removed when not. Otherwise
    the owner, plus the merger when given, becomes the only allowed merger. The
    merger never enters an approvals allowlist, and a given merger also turns on
    `block_on_official_review_requests`, so a CODEOWNERS owner must approve.
    """
    path = f"/api/v1/repos/{team.ORGANIZATION}/{repository}/branch_protections/main"
    current = merge_rules(forge, path)
    users = [owner, merger] if merger else [owner]
    if (
        preserve
        and current["enable_merge_whitelist"]
        and (current["merge_whitelist_usernames"] or current["merge_whitelist_teams"])
    ):
        kept = [name for name in current["merge_whitelist_usernames"] if name != MERGER]
        users = [*kept, merger] if merger else kept
    expected = {
        "enable_merge_whitelist": True,
        "merge_whitelist_usernames": users,
        "merge_whitelist_teams": current["merge_whitelist_teams"] if preserve else [],
    }
    body = (
        {**expected, "block_on_official_review_requests": True} if merger else expected
    )
    blocked = bool(forge.object(path).get("block_on_official_review_requests"))
    if current == expected and (not merger or blocked):
        return
    forge.call(path, body, method="PATCH")
    raw_after = forge.object(path)
    after = {
        "enable_merge_whitelist": bool(raw_after.get("enable_merge_whitelist")),
        "merge_whitelist_usernames": list(
            raw_after.get("merge_whitelist_usernames") or []
        ),
        "merge_whitelist_teams": list(raw_after.get("merge_whitelist_teams") or []),
    }
    if after != expected or (
        merger and not bool(raw_after.get("block_on_official_review_requests"))
    ):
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

    The hiring caller resolves the portable `reports_to` identity to an agent ID.
    """
    spec: dict[str, Any] = {
        "identity": peer["id"],
        "role": peer.get("role", staffing.PEER_ROLE),
        "name": peer["name"],
        "reports_to": None,
    }
    if peer.get("instructions") is not None:
        spec["instructions"] = peer["instructions"]
    if "can_hire" in peer:
        spec["permissions"] = {
            "canCreateAgents": bool(peer["can_hire"]),
            "canAssignTasks": True,
        }
    for key in PEER_OPTIONS:
        if peer.get(key) is not None:
            spec[key] = peer[key]
    return spec


def hire_spec(peer: dict[str, Any], agents: list[dict[str, Any]]) -> dict[str, Any]:
    spec = peer_spec(peer)
    if peer.get("reports_to") is not None:
        spec["reports_to"] = staffing.live_agent(agents, peer["reports_to"])["id"]
    return spec


def native_peer(
    api: Api, company: str, peer: dict[str, Any], directory: Path | None = None
) -> dict[str, Any]:
    """Seed one peer through the shared staffing path."""
    agents = (
        api.call(f"/api/companies/{company}/agents") if peer.get("reports_to") else []
    )
    return staffing.hire(api, company, hire_spec(peer, agents), directory=directory)


def enroll(directory: Path, forge: Api, repository: str) -> None:
    source = directory / SEED
    if not source.is_file():
        return
    applied = directory / "organization-seeded.json"
    complete = json.loads(applied.read_text()) if applied.is_file() else {}
    peers = json.loads(source.read_text())["peers"]
    if applied.is_file() and all(peer["id"] in complete for peer in peers):
        return
    protect(forge, repository, merger=merger_login(directory.parent))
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
