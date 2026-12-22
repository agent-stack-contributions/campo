"""Reconcile the shared board recipe with a sandbox's existing team."""

import hashlib
import json
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from control_plane.sandbox import (
    board_chat,
    install,
    lead_access,
    managed_models,
    models,
    organization,
    settings,
    staffing,
    team,
    worker_parking,
    worker_runtime,
)
from control_plane.sandbox.services import (
    BOT_NAME,
    Api,
    find_or_create,
    wait,
    zulip_owner,
)

UNIT = "agent-organization-control.service"
SECRETARY = models.SECRETARY
# Records the Secretary agent so only it receives an agent_models choice.
SECRETARY_RECORD = "board-secretary.json"
SECRETARY_NAME = "Board Secretary"
LEAD = "chief-of-staff"
ENABLED = "board-enabled"


def apply(
    requested: bool, inventory: dict[str, Any], tools: Path, forge_port: int
) -> None:
    """Set up or remove the board, then restore the lead's Forgejo access."""
    try:
        configure(requested, inventory, tools)
    finally:
        # Setup can rewrite the lead .env and then fail, so restore it either way.
        # Removing the board leaves that file alone.
        if requested:
            with team.deployment_lock(install.PRIVATE):
                lead_access.re_enroll(install.PRIVATE, f"http://127.0.0.1:{forge_port}")


def configure(requested: bool, inventory: dict[str, Any], tools: Path) -> None:
    private = install.PRIVATE
    active = private / ENABLED
    if not requested:
        if active.is_file():
            install.run("sudo", "systemctl", "disable", "--now", UNIT)
            active.unlink()
        return
    active.touch(mode=0o600)
    if not team.admitted_repository(private / "team"):
        print("Import a repository to finish setting up the board.", flush=True)
        return
    reconcile(inventory, tools)


def reconcile(inventory: dict[str, Any], tools: Path) -> None:
    private = install.PRIVATE
    directory = private / "team"
    seed = managed_models.read(directory / organization.SEED)
    peers = managed_models.read(directory / "organization-seeded.json")
    if {peer["id"] for peer in seed["peers"]} != peers.keys():
        raise RuntimeError("Finish enrolling the reference team's profiles first.")
    if SECRETARY in peers:
        raise RuntimeError("The board reserves the board-secretary role ID.")
    managed = managed_models.read(directory / team.POLICY)
    api = team.paperclip_owner(directory, managed)
    managed_models.require_idle(api, managed["companyId"])
    actors = roster(api, managed, peers)
    secretary_id = actors[SECRETARY]["paperclip_agent_id"]
    settings.atomic_json(directory / SECRETARY_RECORD, {SECRETARY: secretary_id})
    managed_models.apply_peer(
        directory, api.object(f"/api/agents/{secretary_id}"), SECRETARY
    )
    components = inventory["stack_components"]
    origin = components["zulip"]["endpoint"]
    cert = private / "zulip.crt"
    zulip = Api(origin, cert)
    zulip_owner(zulip, install.EMAIL, (private / "zulip-password").read_text().strip())
    layout, accounts = chat_roster(zulip, cert, actors, components["zulip"]["hostname"])
    participants = sorted(account["email"] for account in accounts.values())
    owner_email = next(
        line.partition("=")[2]
        for line in (private / "hermes.env").read_text().splitlines()
        if line.startswith("ZULIP_OWNER_EMAIL=")
    )
    senders = ",".join([owner_email, *participants])
    home_channel = layout.get("channel")
    for role, actor in actors.items():
        if role not in {"chair", LEAD}:
            agent = api.object(f"/api/agents/{actor['paperclip_agent_id']}")
            if role in peers and not peer_ready(agent):
                continue
            environment = board_chat.profile_env(
                accounts[role], origin, senders, home_channel
            )
            connect_worker(directory, agent, environment)
    configure_lead(inventory, tools, ",".join(participants), home_channel)
    path = stage_inputs(layout, accounts["service"]["key"], actors)
    deploy(inventory, tools, api, managed, path)
    print("The private Campo Board channel is ready in Zulip.", flush=True)


def peer_ready(agent: dict[str, Any]) -> bool:
    # Keep paused seats for open motions and vote counts. Transitional states
    # still fail: neither the pause nor a usable profile is confirmed yet.
    if agent["lifecycleState"] == "paused":
        return False
    if agent["lifecycleState"] != "ready":
        raise RuntimeError(f"{agent['name']} must be ready before joining the board.")
    return True


def roster(api: Api, managed: dict[str, Any], peers: dict[str, str]) -> dict[str, Any]:
    company = managed["companyId"]
    secretary = staffing.hire(
        api,
        company,
        {
            "identity": SECRETARY,
            "role": staffing.SECRETARY_ROLE,
            "name": SECRETARY_NAME,
            "reports_to": None,
        },
    )
    secretary = wait(
        "the managed Board Secretary profile",
        lambda: api.object(f"/api/agents/{secretary['id']}"),
        lambda row: row["lifecycleState"] == "ready",
    )
    project = api.object(f"/api/projects/{managed['projectId']}")
    actors: dict[str, Any] = {
        "chair": {"name": "Campo Owner", "kind": "chair"},
        LEAD: {
            "name": BOT_NAME,
            "kind": "chief",
            "paperclip_agent_id": project["leadAgentId"],
        },
        SECRETARY: {
            "name": SECRETARY_NAME,
            "kind": "secretary",
            "paperclip_agent_id": secretary["id"],
        },
    }
    for role, agent_id in peers.items():
        agent = api.object(f"/api/agents/{agent_id}")
        peer_ready(agent)
        actors[role] = {
            "name": agent["name"],
            "kind": "head",
            "paperclip_agent_id": agent_id,
        }
    return actors


def chat_roster(
    zulip: Api, cert: Path, actors: dict[str, Any], authority: str
) -> tuple[dict[str, Any], dict[str, Any]]:
    owner = zulip.object("/api/v1/users/me")
    accounts = {
        role: board_chat.bot(
            zulip, "campo" if role == LEAD else f"campo-{role}", actor["name"], cert
        )
        for role, actor in actors.items()
        if role != "chair"
    }
    accounts["service"] = board_chat.bot(
        zulip, "campo-board", "Campo Board Service", cert
    )
    channel = board_chat.channel(
        zulip, [owner["user_id"], *(account["id"] for account in accounts.values())]
    )
    target = urlsplit(zulip.origin)
    # A portless HTTPS endpoint uses 443 for the board's direct TLS connection.
    port = target.port if target.port is not None else 443
    return {
        "channel": channel,
        "accounts": {str(owner["user_id"]): "chair"}
        | {
            str(account["id"]): role
            for role, account in accounts.items()
            if role != "service"
        },
        "standing_heads": [
            role for role, actor in actors.items() if actor["kind"] == "head"
        ],
        "secretary_id": accounts["service"]["id"],
        "meeting_secretary_id": accounts[SECRETARY]["id"],
        "meeting_lead": LEAD,
        "runner_actor": "chair",
        "timezone": "UTC",
        "email": accounts["service"]["email"],
        "tls_host": target.hostname,
        "lan_address": "127.0.0.1",
        "lan_port": port,
        "web_url": f"https://{authority}",
    }, accounts


def connect_worker(
    directory: Path,
    agent: dict[str, Any],
    environment: dict[str, str],
) -> None:
    worker_parking.pin(directory, agent)
    agent_id = agent["id"]
    state = directory.parent / worker_parking.PROFILES
    applied = managed_models.read(state)
    fingerprint = hashlib.sha256(
        json.dumps(
            {"environment": environment, "config": board_chat.ZULIP_PROFILE_CONFIG},
            sort_keys=True,
        ).encode()
    ).hexdigest()
    unchanged = applied.get(agent_id) == fingerprint
    # A worker may have started before Zulip was ready during an upgrade.
    # Saved settings only let us skip the restart if the adapter connected.
    with worker_runtime.worker_running(directory, agent):
        if unchanged and board_chat.connected(directory, agent):
            return
        if not unchanged and staffing.identity_of(agent) == SECRETARY:
            board_chat.install_secretary(directory, agent)
        board_chat.worker(directory, agent, environment)
    settings.atomic_json(state, applied | {agent_id: fingerprint})


def configure_lead(
    inventory: dict[str, Any],
    tools: Path,
    participants: str,
    home_channel: int | None = None,
) -> None:
    path = install.PRIVATE / "hermes.env"
    values = {
        "ZULIP_STREAM_OVERRIDES": json.dumps(
            {board_chat.CHANNEL: {"chatmode": "oncall"}}
        ),
        "ZULIP_HISTORY_MODE": "always",
        # Hermes treats Zulip streams as sender-scoped. The adapter still
        # checks DMs against the lead's existing Zulip-only allowlist.
        "GATEWAY_ALLOWED_USERS": participants,
    }
    if home_channel is not None:
        values["ZULIP_HOME_CHANNEL"] = str(home_channel)
    lines = path.read_text().splitlines()
    new = [line for line in lines if line.partition("=")[0] not in values]
    new.extend(f"{key}={value}" for key, value in values.items())
    hermes = inventory["stack_components"]["hermes"]
    role = hermes["roles"][0]
    configuration = role.setdefault("configuration", {})
    before_config = json.dumps(configuration, sort_keys=True)
    board_chat.apply_zulip_config(configuration)
    after_config = json.dumps(configuration, sort_keys=True)
    marker = install.PRIVATE / "board-lead-settings"
    applied = hashlib.sha256(
        json.dumps(
            {"env": values, "config": board_chat.ZULIP_PROFILE_CONFIG}, sort_keys=True
        ).encode()
    ).hexdigest()
    if (
        lines == new
        and before_config == after_config
        and marker.is_file()
        and marker.read_text() == applied
    ):
        return
    path.write_text("\n".join(new) + "\n")
    role["config_generation"] = uuid.uuid4().hex
    scoped = inventory | {
        "stack_components": {"hermes": hermes},
        "stack_sensitive": {"hermes": inventory["stack_sensitive"]["hermes"]},
    }
    install.play(scoped, tools=tools, inventory=install.PRIVATE / "board-lead.json")
    install.save_inventory(inventory, install.PRIVATE / "inventory.json")
    marker.write_text(applied)


def stage_inputs(
    layout: dict[str, Any], service_key: str, actors: dict[str, Any]
) -> Path:
    path = install.PRIVATE / "board"
    path.mkdir(mode=0o700, exist_ok=True)
    settings.atomic_json(
        path / "policy.json",
        {
            "actors": actors,
            "department_hosts": {},
            "tool_reviewers": {},
            "security_hold_reviewers": [],
            "board_update_readers": [],
        },
    )
    settings.atomic_json(path / "board-layout.json", layout)
    (path / "zulip.pem").write_bytes((install.PRIVATE / "zulip.crt").read_bytes())
    (path / "board-zulip.token").write_text(service_key + "\n")
    return path


def deploy(
    inventory: dict[str, Any],
    tools: Path,
    api: Api,
    managed: dict[str, Any],
    path: Path,
) -> None:
    parent = paperclip_service_key(path, api, managed)
    paperclip = inventory["stack_components"]["paperclip"]
    company = api.object("/api/companies/" + managed["companyId"])
    web = paperclip.get("browser_endpoint") or paperclip["endpoint"]
    (path / "paperclip.conf").write_text(
        f"PAPERCLIP_COMPANY_ID={managed['companyId']}\n"
        f"PAPERCLIP_PROJECT_ID={managed['projectId']}\n"
        f"PAPERCLIP_COMPANY_WEB_URL={web}/{company['issuePrefix']}\n"
        f"PAPERCLIP_PORT={paperclip['port']}\n"
        f"PAPERCLIP_BOARD_PARENT={parent}\n"
    )
    install.play(
        inventory | {"board_inputs_directory": str(path)},
        "components/governance/board/deploy/board-governance.yml",
        tools=tools,
        inventory=install.PRIVATE / "board-inventory.json",
    )


def paperclip_service_key(path: Path, api: Api, managed: dict[str, Any]) -> str:
    company = f"/api/companies/{managed['companyId']}"
    project = managed["projectId"]
    agent = find_or_create(
        api,
        f"{company}/agents",
        "Campo Board Service",
        {
            "adapterType": "process",
            # The bridge key files tickets. Retest that assignments don't start runs.
            "runtimeConfig": {
                "heartbeat": {"enabled": False, "wakeOnAssignment": False}
            },
            "permissions": {"canAssignTasks": True},
            "metadata": {"campoBoardService": True},
        },
    )
    if (agent.get("metadata") or {}).get("campoBoardService") is not True:
        raise RuntimeError(
            "Another Paperclip agent already uses the board service name."
        )
    parent = api.call(
        f"{company}/issues",
        {
            "title": "Board follow-ups",
            "description": "The board service files authorized follow-ups here.",
            "projectId": project,
            "assigneeAgentId": agent["id"],
            "status": "backlog",
            "idempotencyKey": f"campo-board-followups:{project}",
            "allowDuplicate": True,
        },
    )
    if parent["projectId"] != project or parent["assigneeAgentId"] != agent["id"]:
        raise RuntimeError("The Paperclip follow-up parent is outside the board scope.")
    actors = managed_models.read(path / "policy.json")["actors"]
    scope = {
        "kind": "task_bridge",
        "parentIssueId": parent["id"],
        "allowedAssigneeAgentIds": sorted(
            actor["paperclip_agent_id"]
            for actor in actors.values()
            if "paperclip_agent_id" in actor
        ),
    }
    provision_delivery_key(path, api, agent["id"], scope)
    return str(parent["id"])


def provision_delivery_key(
    path: Path, api: Api, agent_id: str, scope: dict[str, Any]
) -> None:
    token = path / "paperclip.token"
    marker = path / "paperclip-key.json"
    saved = managed_models.read(marker) if marker.is_file() else {}
    route = f"/api/agents/{agent_id}/keys"
    name = "Board follow-up delivery"
    keys = [
        key
        for key in api.call(route)
        if key["name"] == name and key["revokedAt"] is None
    ]
    if (
        saved.get("scope") != scope
        or not (token.is_file() and token.stat().st_size)
        or (saved.get("id") not in {key["id"] for key in keys})
    ):
        issued = api.call(route, {"name": name, "scope": scope})
        token.touch(mode=0o600)
        token.write_text(issued["token"] + "\n")
        saved = {"id": issued["id"], "scope": scope}
        settings.atomic_json(marker, saved)
    for key in keys:
        if key["id"] != saved["id"]:
            api.call(f"{route}/{key['id']}", method="DELETE")
