"""Reconfigure an idle managed Hermes profile through its own Dashboard."""

import hashlib
import json
from pathlib import Path
from typing import Any
from urllib.parse import quote

from control_plane.sandbox import (
    hermes_dashboard,
    models,
    settings,
    staffing,
    team,
    worker_runtime,
)
from control_plane.sandbox.held_runs import held_drain
from control_plane.sandbox.services import Api, ApiError, docker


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


def route_digest(model: dict[str, Any], key: str | None, *, assigned: bool) -> str:
    return hashlib.sha256(
        json.dumps([model, key, assigned], sort_keys=True).encode()
    ).hexdigest()


def needs_change(
    applied: dict[str, Any],
    agent_id: str,
    model: dict[str, Any],
    key: str | None,
    *,
    assigned: bool,
) -> bool:
    return applied.get(agent_id) != route_digest(model, key, assigned=assigned)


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
    digest = route_digest(model, key, assigned=assigned)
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
    with worker_runtime.worker_running(directory, agent):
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
    if "config" in request:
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


def apply_peer(
    directory: Path, agent: dict[str, Any], role: str, *, catalog: bool = False
) -> None:
    routes = read(directory.parent / "model-routes.json")
    names = read(directory.parent / "model-route-names.json")
    route = catalog_key(role, routes, names) if catalog else role
    if not catalog and role not in names.get("assignments", routes):
        return
    if route is not None and route in routes:
        key = read(directory.parent / "model-keys.json").get(route)
        apply_agent(directory, agent, routes[route], key, assigned=True)


def _run_issue_id(run: dict[str, Any]) -> str | None:
    context = run.get("contextSnapshot")
    context_id = context.get("issueId") if isinstance(context, dict) else None
    for value in (
        run.get("issueId"),
        run.get("nativeIssueId"),
        context_id,
        run.get("taskId"),
        run.get("issueIdentifier"),
    ):
        if isinstance(value, str) and value:
            return value
    return None


def _stale_queued_run(api: Api, run: dict[str, Any]) -> bool:
    """Only a queued run on a terminal issue is safe to ignore."""
    if run.get("status") != "queued":
        return False
    issue_id = _run_issue_id(run)
    if issue_id is None:
        return False
    encoded_issue_id = quote(issue_id, safe="")
    try:
        issue = api.call(f"/api/issues/{encoded_issue_id}")
    except ApiError as error:
        run_id = run.get("id") or run.get("runId") or "<unknown>"
        raise RuntimeError(
            "Wait for active Paperclip runs before changing sandbox state; "
            f"could not verify run {run_id} issue {issue_id}: {error}"
        ) from error
    return isinstance(issue, dict) and issue.get("status") in {"cancelled", "done"}


def active_runs(api: Api, company: str) -> list[Any]:
    """Return runs that can still interrupt a sandbox operation."""
    runs = api.call(f"/api/companies/{company}/live-runs")
    if not runs:
        return []
    if not isinstance(runs, list):
        raise RuntimeError(f"Paperclip live-runs for {company} did not return a list.")
    queued = any(isinstance(r, dict) and r.get("status") == "queued" for r in runs)
    held = held_drain(api) if queued else None
    active = []
    for run in runs:
        if held and isinstance(run, dict) and run.get("status") == "queued":
            continue
        if isinstance(run, dict) and _stale_queued_run(api, run):
            continue
        active.append(run)
    # A long queue can hide a running run from the 50 newest live runs.
    if held and not active and (held.get("activeRuns") or held.get("pendingWakes")):
        active.append({"status": "running"})
    return active


def require_idle(api: Api, company: str) -> None:
    if active_runs(api, company):
        raise RuntimeError(
            "Wait for active Paperclip runs before changing model settings."
        )


def is_managed(agent: dict[str, Any]) -> bool:
    return bool((agent.get("adapterConfig") or {}).get("managedProfile"))


def seeded_identities(directory: Path) -> dict[str, str]:
    seeded = read(directory / "organization-seeded.json")
    # The board records the Secretary it created; a metadata marker alone is not trusted.
    seeded |= read(directory / "board-secretary.json")
    return {agent_id: identity for identity, agent_id in seeded.items()}


def seeded_identity(agent: dict[str, Any], seeds: dict[str, str]) -> str | None:
    # An identity is immutable; neither an unseeded nor a conflicting one is trusted.
    identity = seeds.get(agent["id"])
    return identity if staffing.identity_of(agent) in (None, identity) else None


def catalog_key(
    alias: str, routes: dict[str, Any], names: dict[str, Any]
) -> str | None:
    # Older sandboxes have a flat route file without catalog/assignment provenance.
    key: str | None = names.get("catalog", {}).get(alias) if names else alias
    if key in routes and key not in ("lead", "default"):
        return key
    return None


def route_for(
    agent: dict[str, Any],
    routes: dict[str, Any],
    identity: str | None,
    role: str | None,
    names: dict[str, Any],
) -> str | None:
    """The assigned route, or None when the teammate inherits the default.

    A removed catalog entry aborts `apply` rather than skipping that teammate:
    Paperclip is the staffing source of truth, so skipping would silently leave
    the teammate running on a deleted/stale model or fall back to a paid
    `default_model` while `apply` reported success. Before changing this to skip
    or warn, test that `campo sandbox doctor` and `staff list` surface the
    orphaned binding and that `reconcile` never silently overwrites it with
    `default_model`.
    """
    explicit = staffing.model_of(agent)
    if explicit is not None:
        key = catalog_key(explicit, routes, names)
        if key is None:
            raise RuntimeError(
                f"{agent['name']} has a Paperclip campoModel ({explicit!r}) that is "
                "not in the sandbox model catalog. Restore it in models and apply again."
            )
        return key
    assignments = names.get("assignments", routes)
    return next(
        (
            name
            for name in (identity, role)
            if name in assignments
            and name in routes
            and name not in ("lead", "default")
        ),
        None,
    )


def _desired_route(  # noqa: PLR0913 -- reconcile's route inputs are distinct
    agent: dict[str, Any],
    *,
    routes: dict[str, Any],
    names: dict[str, Any],
    keys: dict[str, Any],
    applied: dict[str, Any],
    seeds: dict[str, str],
    declared: dict[str, str],
    default_key: str | None,
    default_changed: bool,
    api: Api,
) -> tuple[dict[str, Any], str | None, bool] | None:
    """The (model, key, assigned) a managed agent should run, or None to skip."""
    # Paused identities stay paused (1-identity-1-model evaluation history),
    # so skip them on apply instead of failing the upgrade waiting for ready.
    if not is_managed(agent) or agent["lifecycleState"] in ("terminated", "paused"):
        return None
    identity = seeded_identity(agent, seeds)
    role = declared.get(identity, staffing.PEER_ROLE) if identity else None
    if identity and role:
        metadata = agent.get("metadata") or {}
        if (
            metadata.get(staffing.IDENTITY) != identity
            or staffing.role_of(agent) != role
        ):
            agent = staffing.classify(api, agent, identity, role)
    key = route_for(agent, routes, identity, role, names)
    if key is not None:
        return (routes[key], keys.get(key), True)
    if default_changed or agent["id"] in applied:
        return (routes["default"], default_key, False)
    return None


def reconcile(
    directory: Path,
    policy: dict[str, Any],
    api: Api,
    *,
    default_changed: bool,
    require_idle_when_needed: bool = False,
) -> None:
    routes = read(directory.parent / "model-routes.json")
    names = read(directory.parent / "model-route-names.json")
    keys = read(directory.parent / "model-keys.json")
    applied = read(directory / "managed-models.json")
    seeds = seeded_identities(directory)
    declared = staffing.declared_roles(read(directory / "organization.json"))
    default = directory.parent / "model-key"
    default_key = default.read_text().strip() if default.is_file() else None
    failures: list[str] = []
    idle_checked = False
    for agent in api.call(f"/api/companies/{policy['companyId']}/agents"):
        if (
            default_changed
            and is_managed(agent)
            and agent["lifecycleState"] == "paused"
            and agent["id"] not in applied
        ):
            # This teammate misses the new default while paused. Without an entry,
            # the first apply after the pause would not know that it has to catch up.
            applied[agent["id"]] = None
            settings.atomic_json(
                directory / "managed-models.json",
                read(directory / "managed-models.json") | {agent["id"]: None},
            )
        try:
            desired = _desired_route(
                agent,
                routes=routes,
                names=names,
                keys=keys,
                applied=applied,
                seeds=seeds,
                declared=declared,
                default_key=default_key,
                default_changed=default_changed,
                api=api,
            )
        except RuntimeError as error:
            failures.append(str(error))
            continue
        if desired is None:
            continue
        model, key_value, assigned = desired
        if (
            require_idle_when_needed
            and not idle_checked
            and needs_change(applied, agent["id"], model, key_value, assigned=assigned)
        ):
            # Only a profile that actually moves needs an idle sandbox, and the
            # guard runs before the first such move -- so an unchanged apply
            # with a live run is a no-op, while campoModel drift is refused.
            # Let this propagate: no profile has been changed yet.
            require_idle(api, policy["companyId"])
            idle_checked = True
        try:
            apply_agent(directory, agent, model, key_value, assigned=assigned)
        except RuntimeError as error:
            # One not-ready (or otherwise failing) identity must not stop the
            # rest from being reconciled. Report every failure after the loop.
            failures.append(str(error))
    if failures:
        raise RuntimeError("; ".join(failures))


def reconcile_drift(directory: Path) -> None:
    """Apply Paperclip `campoModel` changes when no saved model file changed.

    Unchanged agents are no-ops, so an apply that changes something else still
    works during a live run. Idle is required only before a profile changes.
    """
    policy = read(directory / team.POLICY)
    if not policy:
        return
    api = team.paperclip_owner(directory, policy)
    reconcile(
        directory, policy, api, default_changed=False, require_idle_when_needed=True
    )
