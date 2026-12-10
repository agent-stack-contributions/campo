"""The one way Campo staffs a Paperclip company.

Paperclip is the source of truth for who is on the team. Every managed Hermes
agent Campo creates (the seeded peers, the board Secretary and, later,
`sandbox staff add`) goes through `hire`, which uses Paperclip's native
agent-hires endpoint with a managed profile. Nothing else writes agents.

An agent carries two metadata keys:
  campoIdentity  a stable slug, unique per company, never changed once set
  campoRole      the role pool the agent belongs to; it can change
`campoSeedRole` is the older name for the identity. Revisions before this one
find their agents by it, so `hire` keeps writing it. Dropping it is a later
decision, once no supported revision reads it.
"""

import json
import re
from typing import Any

from campo_app.sandbox.services import GATEWAY_DEFAULTS, Api

SLUG = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")
IDENTITY, ROLE, LEGACY = "campoIdentity", "campoRole", "campoSeedRole"
# Role pools every sandbox knows. A peer may name its own pool with `role`.
PEER_ROLE = "peer"
SECRETARY_ROLE = "secretary"
LEAD = "lead"


def role_pools(conf: dict[str, Any]) -> set[str]:
    """Role pools a sandbox config declares: peer roles plus the built-in ones."""
    peers = conf.get("organization", {}).get("peers", [])
    return {peer.get("role", PEER_ROLE) for peer in peers} | (
        {SECRETARY_ROLE} if conf.get("board") else set()
    )


def declared_roles(seed: dict[str, Any]) -> dict[str, str]:
    """Identity -> role pool for the seeded peers and the board Secretary."""
    roles = {peer["id"]: peer.get("role", PEER_ROLE) for peer in seed.get("peers", [])}
    return roles | {"board-secretary": SECRETARY_ROLE}


def slug(value: object, what: str) -> str:
    if not isinstance(value, str) or not SLUG.fullmatch(value):
        raise ValueError(f"{what} must be a lowercase slug of 1 to 63 characters.")
    return value


def identity_of(agent: dict[str, Any]) -> str | None:
    """The agent's identity, or None when it is unclassified."""
    metadata = agent.get("metadata") or {}
    value = metadata.get(IDENTITY) or metadata.get(LEGACY)
    return value if isinstance(value, str) and value else None


def role_of(agent: dict[str, Any]) -> str | None:
    value = (agent.get("metadata") or {}).get(ROLE)
    return value if isinstance(value, str) and value else None


def merge_metadata(
    api: Api, agent: dict[str, Any], updates: dict[str, Any]
) -> dict[str, Any]:
    """Read the agent's metadata, merge `updates` and write it back.

    Other keys (for example campoBoardService) are always kept.
    """
    path = f"/api/agents/{agent['id']}"
    current = api.object(path)
    merged = (current.get("metadata") or {}) | updates
    if merged == (current.get("metadata") or {}):
        return current
    api.call(path, {"metadata": merged}, method="PATCH")
    return current | {"metadata": merged}


def classify(
    api: Api, agent: dict[str, Any], identity: str, role: str
) -> dict[str, Any]:
    """Backfill identity and role on an agent that only has the legacy marker."""
    return merge_metadata(
        api, agent, {IDENTITY: identity, ROLE: role, LEGACY: identity}
    )


def hire(api: Api, company: str, spec: dict[str, Any]) -> dict[str, Any]:
    """Return the company's agent for spec["identity"], hiring it if absent.

    spec: identity, role, name, reports_to (an agent ID or None).
    """
    identity = slug(spec["identity"], "A staffing identity")
    role = slug(spec["role"], "A staffing role")
    if identity == role:
        raise ValueError("A staffing identity cannot equal its role pool name.")
    name = spec["name"]
    agents: list[dict[str, Any]] = api.call(f"/api/companies/{company}/agents")
    owned = [row for row in agents if identity_of(row) == identity]
    if len(owned) > 1:
        raise RuntimeError("The sandbox peer marker matches more than one agent.")
    if owned:
        # Identity is immutable; the role and the legacy marker follow the request.
        return classify(api, owned[0], identity, role)
    if any(row["name"].casefold() == name.casefold() for row in agents):
        raise RuntimeError("An existing agent uses the sandbox peer's name.")
    defaults = json.loads(GATEWAY_DEFAULTS.read_text())
    reply = api.call(
        f"/api/companies/{company}/agent-hires",
        {
            "name": name,
            "title": name,
            "role": "general",
            "reportsTo": spec.get("reports_to"),
            "metadata": {IDENTITY: identity, ROLE: role, LEGACY: identity},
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
    # Paperclip contract (`POST /api/companies/{company}/agent-hires`):
    # - Returns `{"agent": <record>, "approval": <record|null>}` on current Paperclip
    #   (or a bare agent record on older builds/fakes), so we unwrap `"agent"` when
    #   present.
    # - When `requireBoardApprovalForNewAgents` is enabled on the company, Paperclip
    #   creates the agent in `status: "pending_approval"` with `approval.status ==
    #   "pending"`; Campo refuses to continue apply until the operator approves it.
    # Re-test against a real Paperclip `agent-hires` call before changing this shape.
    agent: dict[str, Any] = reply["agent"] if "agent" in reply else reply
    if (
        agent.get("status") == "pending_approval"
        or (reply.get("approval") or {}).get("status") == "pending"
    ):
        raise RuntimeError(
            f"Paperclip is waiting for approval to hire {name}. Approve it, then apply again."
        )
    return agent
