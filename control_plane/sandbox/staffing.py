"""The one way Campo staffs a Paperclip company.

Paperclip is the source of truth for who is on the team. Every managed Hermes
agent Campo creates (the seeded peers, the board Secretary and, later,
`sandbox staff add`) goes through `hire`, which uses Paperclip's native
agent-hires endpoint with a managed profile. Nothing else writes agents.

An agent carries these metadata keys:
  campoIdentity   a stable slug, unique per company, never changed once set
  campoRole       the role pool the agent belongs to; it can change
  campoSeniority  junior | standard | senior (set once, then server-owned)
  campoModel      the sandbox model catalog key the agent runs on (set once)
  campoRetired    the identity of a retired agent; the identity is tombstoned
`campoSeedRole` is the older name for the identity. Revisions before this one
find their agents by it, so `hire` keeps writing it. Dropping it is a later
decision, once no supported revision reads it.

The model, the SOUL and the agent's own Paperclip key are settled in the
lifecycle `preparing` phase by `settle`; the model itself is delivered through
the rendered `staffing` policy, never by reconfiguring a hired agent.
"""

import json
import re
import subprocess
import uuid
from pathlib import Path
from typing import Any

from control_plane.sandbox import hermes_dashboard, team
from control_plane.sandbox.services import GATEWAY_DEFAULTS, Api, wait
from control_plane.sandbox.settings import atomic_json

SLUG = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")
IDENTITY, ROLE, LEGACY = "campoIdentity", "campoRole", "campoSeedRole"
SENIORITY, MODEL, RETIRED = "campoSeniority", "campoModel", "campoRetired"
SENIORITIES = ("junior", "standard", "senior")
# Paperclip's `GET /api/companies/{id}/agents` omits terminated agents and refuses any
# query parameter, so a `campoRetired` marker on a terminated agent is invisible to
# `hire`. Campo therefore records each retirement in this guest-private ledger (identity
# to agent id) in the team directory; `GET /api/agents/{id}` still reads terminated rows.
RETIRED_LEDGER = "retired-identities.json"
# Role pools every sandbox knows. A peer may name its own pool with `role`.
PEER_ROLE = "peer"
SECRETARY_ROLE = "secretary"
LEAD = "lead"
KEY_NAME = "Campo organization seed"
# The default writing rule for every managed agent (CAM-217). It names no project
# terms: each repository keeps its own glossary and Vale check, and an agent reads
# that repository's AGENTS.md once it has a checkout. Peers get it in the manager
# brief; `install` appends it to the lead's instructions, and the lead passes it on
# to agents it hires through the native endpoint, since those skip `settle`.
WRITING_BRIEF = """Write task comments, pull requests and documents in plain English.
Use short sentences and common words. Explain each term or acronym the first
time you use it. Once you have a checkout, read its AGENTS.md and follow its
writing rules and glossary.
"""
MANAGER_BRIEF = """Use your own PAPERCLIP_API_KEY and PAPERCLIP_API_URL for Paperclip
work. Send X-Paperclip-Run-Id from the current run on writes. Report your
own task with the reporting tool. If you have hiring permission, use the
native agent-hires endpoint for your company with adapterType hermes_gateway
and adapterConfig {"managedProfile": true}. Keep all work inside your grants.
Use your project workspace URL and branch to start your own checkout.
Set PAPERCLIP_RUN_ID to the current run ID when using the Paperclip CLI from a
Paperclip assignment.
Use CAMPO_VAULT, when set, to share decisions and handoffs with your teammates.
Use CAMPO_INPUTS, when set, to read large inputs. Write lasting results in
CAMPO_OUTPUT_HOME, your folder in CAMPO_OUTPUTS; copy teammates' files there.
"""
# The default reuse rule (CAM-363), delivered like the writing rule. It rides on every
# agent turn, so keep it short. Agents open pull requests through the API, which skips
# pull request templates, so the rule carries the pull request question too.
REUSE_BRIEF = """Use existing tools before writing custom code. First check what the
platform, the framework and proven open-source libraries already do. Don't
reimplement capabilities they already cover unless you record why the existing
option doesn't fit. In each pull request, name the platform feature or library
you checked. Check a package with `pip index versions NAME` or
`npm view NAME version license`. Ask your lead for a missing package with a
permissive license instead of rewriting it.
"""
# Every managed agent gets both rules; the lead copies them to the teammates it hires.
DEFAULT_RULES = REUSE_BRIEF + "\n" + WRITING_BRIEF
MANAGER_BRIEF += "\n" + DEFAULT_RULES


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


def model_of(agent: dict[str, Any]) -> str | None:
    """The sandbox model catalog key a hired agent runs on, if any."""
    value = (agent.get("metadata") or {}).get(MODEL)
    return value if isinstance(value, str) and value else None


def tombstone_of(agent: dict[str, Any]) -> str | None:
    """The identity an agent's retirement tombstoned, if any."""
    value = (agent.get("metadata") or {}).get(RETIRED)
    return value if isinstance(value, str) and value else None


def retired_identities(directory: Path | None) -> dict[str, str]:
    """The retirement ledger: identity to the agent id that held it."""
    if directory is None or not (directory / RETIRED_LEDGER).is_file():
        return {}
    data = json.loads((directory / RETIRED_LEDGER).read_text())
    if not isinstance(data, dict):
        raise ValueError(f"{RETIRED_LEDGER} must map identities to agent ids.")
    return {str(key): str(value) for key, value in data.items()}


def forgejo_login(agent: dict[str, Any]) -> str | None:
    """The Forgejo account the enrollment gives this agent, if its id is one.

    The `pc-<uuid-hex>` naming convention is owned by the Forgejo access plugin
    (`components/forge/forgejo/agent-access/reconcile.py:username`). Keep this in sync if
    that plugin ever changes its username format.
    """
    try:
        return "pc-" + uuid.UUID(str(agent["id"])).hex
    except (KeyError, ValueError):
        return None


def merge_metadata(
    api: Api, agent: dict[str, Any], updates: dict[str, Any]
) -> dict[str, Any]:
    """Read the agent's metadata, merge `updates` and write it back.

    Other keys (for example campoBoardService) are always kept. A ``None``
    value clears a key, which is how `retire` drops the identity markers.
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


def _optional_spec(spec: dict[str, Any]) -> dict[str, Any]:
    extra: dict[str, Any] = {}
    seniority = spec.get("seniority")
    if seniority is not None:
        if seniority not in SENIORITIES:
            raise ValueError("A staffing seniority must be junior, standard or senior.")
        extra["seniority"] = seniority
    for key, label in (
        ("model", "A staffing model"),
        ("access", "A staffing access role"),
    ):
        if spec.get(key) is not None:
            extra[key] = slug(spec[key], label)
    for key in ("instructions", "reports_to"):
        if spec.get(key) is not None:
            extra[key] = spec[key]
    permissions = spec.get("permissions")
    if permissions is not None:
        if not isinstance(permissions, dict) or not permissions:
            raise ValueError("Staffing permissions must be a non-empty mapping.")
        extra["permissions"] = permissions
    return extra


def spec_of(spec: dict[str, Any]) -> dict[str, Any]:
    """Validate a hire request: identity, name, role, seniority, model, reports_to.

    Optional keys are `role` (defaults to the peer pool), `seniority`, `model`
    (a sandbox model catalog key), `permissions` (the Paperclip permission
    body) and `instructions` (the SOUL markdown).
    """
    identity = slug(spec["identity"], "A staffing identity")
    role = slug(spec.get("role") or PEER_ROLE, "A staffing role")
    if identity == role:
        raise ValueError("A staffing identity cannot equal its role pool name.")
    name = spec["name"]
    if not isinstance(name, str) or not name.strip():
        raise ValueError("A hired agent needs a name.")
    return {
        "identity": identity,
        "role": role,
        "name": name.strip(),
        **_optional_spec(spec),
    }


def hire(
    api: Api, company: str, spec: dict[str, Any], directory: Path | None = None
) -> dict[str, Any]:
    """Return the company's agent for spec["identity"], hiring it if absent.

    This is the only writer of agents. The hire body carries the identity, the
    role and, when given, the seniority and model markers, the agent's
    permission grants and its SOUL as a native instructions bundle.
    """
    settled = spec_of(spec)
    identity, role, name = settled["identity"], settled["role"], settled["name"]
    agents: list[dict[str, Any]] = api.call(f"/api/companies/{company}/agents")
    if identity in retired_identities(directory) or any(
        tombstone_of(row) == identity for row in agents
    ):
        raise RuntimeError(
            f"The staffing identity {identity} was retired and cannot be hired again."
        )
    owned = [
        row
        for row in agents
        if identity_of(row) == identity and row.get("lifecycleState") != "terminated"
    ]
    if len(owned) > 1:
        raise RuntimeError("The sandbox peer marker matches more than one agent.")
    if owned:
        # Identity is immutable; the role and the legacy marker follow the request.
        return classify(api, owned[0], identity, role)
    if any(row["name"].casefold() == name.casefold() for row in agents):
        raise RuntimeError("An existing agent uses the sandbox peer's name.")
    defaults = json.loads(GATEWAY_DEFAULTS.read_text())
    metadata: dict[str, Any] = {IDENTITY: identity, ROLE: role, LEGACY: identity}
    for marker, key in ((SENIORITY, "seniority"), (MODEL, "model")):
        if key in settled:
            metadata[marker] = settled[key]
    body: dict[str, Any] = {
        "name": name,
        "title": name,
        "role": settled.get("access", "general"),
        "reportsTo": settled.get("reports_to"),
        "metadata": metadata,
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
    }
    if "permissions" in settled:
        body["permissions"] = settled["permissions"]
    instructions = settled.get("instructions")
    if instructions is not None:
        body["instructionsBundle"] = {
            "entryFile": "SOUL.md",
            "files": {"SOUL.md": instructions},
        }
    # Paperclip contract (`POST /api/companies/{company}/agent-hires`):
    # - Returns `{"agent": <record>, "approval": <record|null>}` on current Paperclip
    #   (or a bare agent record on older builds/fakes), so we unwrap `"agent"` when
    #   present.
    # - When `requireBoardApprovalForNewAgents` is enabled on the company, Paperclip
    #   creates the agent in `status: "pending_approval"` with `approval.status ==
    #   "pending"`; Campo refuses to continue apply until the operator approves it.
    # Re-test against a real Paperclip `agent-hires` call before changing this shape.
    reply = api.call(f"/api/companies/{company}/agent-hires", body)
    agent: dict[str, Any] = reply["agent"] if "agent" in reply else reply
    approval = reply.get("approval") or {}
    if agent.get("status") == "pending_approval" or approval.get("status") == "pending":
        where = approval.get("id") or approval.get("url")
        raise RuntimeError(
            "Paperclip is waiting for approval to hire "
            f"{name}. Approve {where or 'it'}, then apply again."
        )
    return agent


def _check_model(directory: Path, model: str | None) -> None:
    from control_plane.sandbox import managed_models

    if model is None:
        return
    routes = managed_models.read(directory.parent / "model-routes.json")
    names = managed_models.read(directory.parent / "model-route-names.json")
    policy = json.loads((directory / team.POLICY).read_text())
    catalog = (policy.get("staffing") or {}).get("models", {})
    if managed_models.catalog_key(model, routes, names) is None and (
        names or model not in catalog
    ):
        raise RuntimeError(f"Add {model} to the sandbox model catalog.")


def _push_model(directory: Path, row: dict[str, Any], settled: dict[str, Any]) -> None:
    from control_plane.sandbox import managed_models

    model = settled.get("model")
    if model is not None:
        managed_models.apply_peer(directory, row, model, catalog=True)
    else:
        managed_models.apply_peer(directory, row, settled["identity"])


def settle(
    api: Api, directory: Path, agent: dict[str, Any], spec: dict[str, Any]
) -> dict[str, Any]:
    """Finish a hire: wait for readiness, then give the agent its key, SOUL, and model.

    Validates the selected model route against `policy.staffing.models`, writes
    the profile key and SOUL, and pushes the route into the live managed Hermes
    slot via `_push_model` (`managed_models.apply_peer`), matching
    `docs/staffing.md` step 4.
    """
    settled = spec_of(spec)
    name = settled["name"]
    path = f"/api/agents/{agent['id']}"
    row = wait(
        "Hermes readiness for " + name,
        lambda: api.object(path),
        lambda current: current["lifecycleState"] in ("ready", "terminated")
        or bool(current.get("lifecycleError")),
    )
    if row["lifecycleState"] != "ready":
        raise RuntimeError(f"{name} did not settle. Check its Paperclip lifecycle.")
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
    _check_model(directory, settled.get("model"))
    for key in api.call(path + "/keys"):
        if key["name"] == KEY_NAME and key["revokedAt"] is None:
            api.call(f"{path}/keys/{key['id']}", method="DELETE")
    issued = api.call(path + "/keys", {"name": KEY_NAME})
    try:
        hermes_dashboard.put_soul(
            slot,
            profile,
            settled.get("instructions", "").strip() + "\n\n" + MANAGER_BRIEF,
        )
        hermes_dashboard.put_env(slot, profile, "PAPERCLIP_API_KEY", issued["token"])
    except (OSError, RuntimeError, subprocess.SubprocessError):
        api.call(f"{path}/keys/{issued['id']}", method="DELETE")
        raise
    _push_model(directory, row, settled)
    permissions = settled.get("permissions")
    if permissions is not None:
        api.call(path + "/permissions", permissions, method="PATCH")
    return row


def roster(
    api: Api, company: str, retired: bool = False, directory: Path | None = None
) -> list[dict[str, Any]]:
    """The company's managed agents, as the sandbox sees them.

    Only the live ones unless `retired` also asks for the tombstones: a retired
    agent keeps the identity it retired, and carries no role any more. Retired
    agents come from the ledger, because Paperclip's list omits terminated ones.
    """
    rows: list[dict[str, Any]] = []
    agents: list[dict[str, Any]] = api.call(f"/api/companies/{company}/agents")
    if retired:
        seen = {row["id"] for row in agents}
        for agent_id in retired_identities(directory).values():
            if agent_id not in seen:
                agents.append(api.object(f"/api/agents/{agent_id}"))
    for row in agents:
        gone = row.get("lifecycleState") == "terminated"
        if gone and not retired:
            continue
        if not (row.get("adapterConfig") or {}).get("managedProfile"):
            continue
        metadata = row.get("metadata") or {}
        rows.append(
            {
                "id": row["id"],
                "name": row.get("name"),
                "identity": identity_of(row) or (tombstone_of(row) if gone else None),
                "role": role_of(row),
                "seniority": metadata.get(SENIORITY),
                "model": model_of(row),
                "access": row.get("role"),
                "state": row.get("lifecycleState"),
                "forgejo": forgejo_login(row),
            }
        )
    return sorted(rows, key=lambda row: (row["identity"] or "", row["name"] or ""))


def live_agent(agents: list[dict[str, Any]], identity: str) -> dict[str, Any]:
    """The one live agent holding this staffing identity, or a refusal.

    A staffing identity names exactly one live agent, which is what
    `staff add --reports-to` and `staff remove` both resolve to a Paperclip
    agent id. The rule lives here so nothing outside this module re-implements
    it.
    """
    identity = slug(identity, "A staffing identity")
    found = [
        row
        for row in agents
        if identity_of(row) == identity and row.get("lifecycleState") != "terminated"
    ]
    if len(found) > 1:
        raise RuntimeError("The sandbox peer marker matches more than one agent.")
    if not found:
        raise RuntimeError(f"No active agent holds the staffing identity {identity}.")
    return found[0]


def retire(
    api: Api,
    company: str,
    identity: str,
    reassign_to: str | None = None,
    directory: Path | None = None,
) -> dict[str, Any]:
    """Retire an agent: revoke its keys, terminate it and tombstone its identity.

    The identity is written to `campoRetired` and the identity markers are
    cleared, so `hire` refuses to reuse the identity for a new agent. Reports how
    many Paperclip keys that revoked, and returns the agent as `agent`; the
    Forgejo token and the Hermes profile go as Paperclip settles the termination.
    """
    agents: list[dict[str, Any]] = api.call(f"/api/companies/{company}/agents")
    agent = live_agent(agents, identity)
    path = f"/api/agents/{agent['id']}"
    if reassign_to is not None:
        goal = slug(reassign_to, "A staffing identity")
        target = [row for row in agents if identity_of(row) == goal]
        if not target:
            raise RuntimeError(f"No agent holds the staffing identity {goal}.")
        for row in agents:
            if row.get("reportsTo") == agent["id"]:
                api.call(
                    f"/api/agents/{row['id']}",
                    {"reportsTo": target[0]["id"]},
                    method="PATCH",
                )
    # Count live keys before calling terminate, because Paperclip's terminate route
    # revokes keys itself; terminate runs first so a refusal (e.g. a live run or open
    # issues) leaves an active agent with its working keys intact.
    live_before = sum(
        1 for key in api.call(path + "/keys") if key.get("revokedAt") is None
    )
    api.call(path + "/terminate", method="POST")
    # Clean up any key Paperclip did not already revoke during terminate.
    for key in api.call(path + "/keys"):
        if key.get("revokedAt") is None:
            api.call(f"{path}/keys/{key['id']}", method="DELETE")
    if directory is not None:
        ledger = retired_identities(directory)
        ledger[identity] = agent["id"]
        atomic_json(directory / RETIRED_LEDGER, ledger)
    merge_metadata(
        api, agent, {IDENTITY: None, ROLE: None, LEGACY: None, RETIRED: identity}
    )
    return {"agent": agent, "revoked": live_before}
