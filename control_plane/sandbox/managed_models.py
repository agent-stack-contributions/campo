"""Reconfigure an idle managed Hermes profile through its own Dashboard."""

import hashlib
import json
from pathlib import Path
from typing import Any

from control_plane.sandbox import hermes_dashboard, models, settings, staffing, team
from control_plane.sandbox.services import Api, docker


def read(path: Path) -> dict[str, Any]:
    value: dict[str, Any] = json.loads(path.read_text()) if path.is_file() else {}
    return value


def slot_for(directory: Path, agent: dict[str, Any]) -> dict[str, Any]:
    profile = "paperclip-" + agent["id"]
    binding = agent["adapterConfig"]
    slots = team.entries(directory, team.POLICY) + team.entries(
        directory, team.REGISTRY
    )
    for slot in slots:
        if (
            binding.get("expectedProfile") == profile
            and binding.get("apiBaseUrl")
            == f"http://127.0.0.1:{slot['port']}/p/{profile}"
            and binding.get("managedProfileAdminOrigin", slot["adminUrl"])
            == slot["adminUrl"]
        ):
            return slot
    raise RuntimeError("The agent has no matching managed Hermes profile.")


def route_update(model: dict[str, Any], key_env: str | None) -> dict[str, Any]:
    # The native config API merges fields. Clear old route values explicitly.
    config = models.render({}, model, key_env, guest=True)
    config["model"] = (
        dict.fromkeys(("base_url", "api_key", "key_env", "api_mode", "context_length"))
        | config["model"]
    )
    config["agent"].setdefault("reasoning_effort", "")
    # PUT /api/config deep-merges the update over the saved config
    # (hermes_cli.config._deep_merge), so leaving fallback_model out would keep an
    # earlier fallback, and a dict would keep an earlier fallback's base_url and
    # key_env. A list replaces whatever was saved, and
    # hermes_cli.fallback_config.get_fallback_chain reads an empty one as no
    # entries; config.py documents fallback_model as "a single dict or chain
    # list". If a Hermes update stops replacing lists or stops reading [] as
    # empty, a removed fallback silently stays in force. The unit tests apply
    # copies of both rules; RUN_NATIVE_HERMES_FALLBACK=1 runs
    # tests/test_sandbox_hermes_fallback_native.py, which checks the copies
    # against the pinned Hermes image.
    fallback = config.get("fallback_model")
    config["fallback_model"] = [fallback] if fallback else []
    if models.PROVIDER in config.get("providers", {}):
        config["providers"][models.PROVIDER].setdefault("key_env", None)
    return config


def apply_agent(
    directory: Path,
    agent: dict[str, Any],
    model: dict[str, Any],
    key: str | None,
    *,
    assigned: bool,
) -> None:
    marker = directory / "managed-models.json"
    applied = read(marker)
    digest = hashlib.sha256(
        json.dumps([model, key, assigned], sort_keys=True).encode()
    ).hexdigest()
    if applied.get(agent["id"]) == digest:
        return
    if agent["lifecycleState"] != "ready":
        raise RuntimeError(
            f"Wait for {agent['name']}'s managed profile to become ready."
        )
    # Remember a partially applied change even when reverting the first override.
    applied[agent["id"]] = None
    settings.atomic_json(marker, applied)
    slot = slot_for(directory, agent)
    try:
        reconfigure(agent, model, key, assigned=assigned, slot=slot)
    except RuntimeError as error:
        raise RuntimeError(f"{error}{gateway_errors(slot, agent)}") from None
    applied[agent["id"]] = digest
    settings.atomic_json(marker, applied)
    print(f"{agent['name']} now uses {model['name']}.", flush=True)


# Hermes redacts credentials in its logs. Show the end of the last gateway life.
GATEWAY_ERRORS = (
    'tail -n 6 "$1/logs/gateway.log" 2>/dev/null; tail -n 2 "$1/gateway-starts.log" 2>/dev/null;'
    ' tail -n 30 "/opt/data/logs/gateways/${1##*/}/current" 2>/dev/null'
    " | grep -v -E '[│┌└├]' | tail -n 15; true"
)


# Hermes reports a stopped gateway as soon as it tears down, but the process can
# take much longer to exit: about 40 s on a loaded 3-CPU guest. A start sent in
# that window only sets s6's want-up flag; the old process then exits 0, the
# native finish script maps a clean exit to "don't restart" and s6 clears the
# flag again, leaving the gateway down without an error. Wait for s6 to report
# the process and its finish script down first. The limit stays below the 90 s
# Docker command timeout.
GATEWAY_EXIT_WAIT_MS = "80000"


def wait_for_gateway_exit(slot: dict[str, Any], profile: str) -> None:
    try:
        docker(
            "exec",
            hermes_dashboard.slot_container(slot),
            "/command/s6-svwait",
            "-D",
            "-t",
            GATEWAY_EXIT_WAIT_MS,
            f"/run/hermes-service/gateway-{profile}",
        )
    except RuntimeError as error:
        raise RuntimeError(
            f"The {profile} gateway process did not exit after its stop: {error}"
        ) from None


def gateway_errors(slot: dict[str, Any], agent: dict[str, Any]) -> str:
    try:
        output = docker(
            "exec",
            hermes_dashboard.slot_container(slot),
            "sh",
            "-c",
            GATEWAY_ERRORS,
            "sh",
            f"/opt/data/profiles/paperclip-{agent['id']}",
        )
    except (RuntimeError, KeyError):
        return ""
    lines = [line.strip()[:300] for line in output.splitlines() if line.strip()]
    return "".join(f"\n  {line}" for line in lines)


def reconfigure(
    agent: dict[str, Any],
    model: dict[str, Any],
    key: str | None,
    *,
    assigned: bool,
    slot: dict[str, Any],
) -> None:
    key_env = models.key_env(
        model, models.ASSIGNED_KEY_ENV if assigned else models.KEY_ENV
    )
    assigned_env = models.key_env(model, models.ASSIGNED_KEY_ENV)
    profile = "paperclip-" + agent["id"]
    request = {
        "slot": slot,
        "profile": profile,
        "config": route_update(model, key_env if key else None),
        "key": key if assigned else None,
        "keyEnv": assigned_env,
        "clearEnv": [
            name
            for name in (models.ASSIGNED_KEY_ENV, models.OAUTH_TOKEN_ENV)
            if name != assigned_env
        ],
    }
    restart_with(slot, request)


def config_calls(request: dict[str, Any]) -> list[dict[str, Any]]:
    """The Dashboard writes that move a profile to a new route or environment."""
    profile = request["profile"]
    calls = []
    if request.get("keyEnv"):
        calls.append(
            hermes_dashboard.env_call(profile, request["keyEnv"], request["key"])
        )
    # A route change can move the credential to another variable; drop the old one.
    for name in request.get("clearEnv", []):
        calls.append(hermes_dashboard.env_call(profile, name, None))
    for name, value in request.get("environment", {}).items():
        calls.append(hermes_dashboard.env_call(profile, name, value))
    calls.append(hermes_dashboard.config_call(profile, request["config"]))
    return calls


def restart_with(slot: dict[str, Any], request: dict[str, Any]) -> None:
    """Stop a managed gateway, wait for its process to exit, then change and start it.

    The management port is only reachable in Paperclip's network namespace and
    the worker never gets its token. Native stop refuses live Hermes sessions.
    Each step is its own Docker command, so each has the full 90 s bound.
    """
    profile = request["profile"]
    hermes_dashboard.gateway_stop(slot, profile)
    wait_for_gateway_exit(slot, profile)
    hermes_dashboard.call(slot, profile, config_calls(request))
    hermes_dashboard.gateway_start(slot, profile)


def apply_peer(directory: Path, agent: dict[str, Any], role: str) -> None:
    routes = read(directory.parent / "model-routes.json")
    if role in routes:
        key = read(directory.parent / "model-keys.json").get(role)
        apply_agent(directory, agent, routes[role], key, assigned=True)


def require_idle(api: Api, company: str) -> None:
    if api.call(f"/api/companies/{company}/live-runs"):
        raise RuntimeError(
            "Wait for active Paperclip runs before changing model settings."
        )


def reconcile(
    directory: Path,
    policy: dict[str, Any],
    api: Api,
    *,
    default_changed: bool,
) -> None:
    routes = read(directory.parent / "model-routes.json")
    keys = read(directory.parent / "model-keys.json")
    applied = read(directory / "managed-models.json")
    seeded = read(directory / "organization-seeded.json")
    # The board records the Secretary it created; a metadata marker alone is not trusted.
    seeded |= read(directory / "board-secretary.json")
    seed_identities = {agent_id: identity for identity, agent_id in seeded.items()}
    declared = staffing.declared_roles(read(directory / "organization.json"))
    default = directory.parent / "model-key"
    default_key = default.read_text().strip() if default.is_file() else None
    for agent in api.call(f"/api/companies/{policy['companyId']}/agents"):
        adapter = agent.get("adapterConfig") or {}
        if not adapter.get("managedProfile") or agent["lifecycleState"] == "terminated":
            continue
        # Only agents Campo seeded are trusted with an identity. Backfill agents
        # staffed before campoIdentity and campoRole existed, then read them.
        identity = seed_identities.get(agent["id"])
        metadata = agent.get("metadata") or {}
        role = declared.get(identity or "", staffing.PEER_ROLE)
        if identity and staffing.identity_of(agent) not in (None, identity):
            identity = None  # Identity is immutable: a conflicting one is not trusted.
        elif identity and (
            metadata.get(staffing.IDENTITY) != identity
            or metadata.get(staffing.ROLE) != role
        ):
            agent = staffing.classify(api, agent, identity, role)
        key = next(
            (
                name
                for name in (identity, staffing.role_of(agent) if identity else None)
                if name in routes and name not in ("lead", "default")
            ),
            None,
        )
        if key is not None:
            apply_agent(directory, agent, routes[key], keys.get(key), assigned=True)
        elif default_changed or agent["id"] in applied:
            apply_agent(
                directory, agent, routes["default"], default_key, assigned=False
            )
