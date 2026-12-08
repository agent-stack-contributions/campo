"""Reconfigure an idle managed Hermes profile through its own Dashboard."""

import hashlib
import json
from pathlib import Path
from typing import Any

from campo_app.sandbox import models, settings, team
from campo_app.sandbox.services import Api, container, docker

# The management port is only reachable in Paperclip's network namespace. The
# worker never gets this port's token. Native stop refuses live Hermes sessions.
RECONFIGURE = """
const fs = require("node:fs");
const {phase, slot, profile, config, key, keyEnv, clearEnv = [], environment = {}} = JSON.parse(fs.readFileSync(0, "utf8"));
const auth = fs.readFileSync(slot.adminTokenFile, "utf8").trim();
async function request(path, method = "GET", data, allowMissing = false) {
    const response = await fetch(new URL(path, slot.adminUrl), {
        method, redirect: "error", signal: AbortSignal.timeout(6000),
        headers: {"X-Hermes-Session-Token": auth, "Content-Type": "application/json"},
        body: data === undefined ? undefined : JSON.stringify(data),
    });
    if (allowMissing && response.status === 404) {
        await response.body?.cancel();
        return;
    }
    if (!response.ok) {
        await response.body?.cancel();
        throw Error(method + " " + path.split("?")[0] + " returned HTTP " + response.status);
    }
    return response.json();
}
const suffix = "?profile=" + encodeURIComponent(profile);
const status = () => request("/api/status" + suffix);
const sleep = () => new Promise(resolve => setTimeout(resolve, 600));
async function gatewayAction(verb) {
    const action = await request("/api/gateway/" + verb + suffix, "POST");
    for (let i = 0; i < 25; i++) {
        const result = await request("/api/actions/gateway-" + verb + "/status?lines=1");
        if (result.pid !== action.pid) throw Error(`Profile ${verb} action changed`);
        if (!result.running) {
            if (result.exit_code !== 0) throw Error(`Profile ${verb} action failed`);
            return;
        }
        await sleep();
    }
    throw Error(`Profile ${verb} action did not finish`);
}
(async () => {
    if (phase === "stop") {
        const before = await status();
        if (before.gateway_running) {
            // The dashboard acknowledges the spawn before the native stop command exits.
            await gatewayAction("stop");
            for (let i = 0; i < 30 && (await status()).gateway_running; i++) await sleep();
            if ((await status()).gateway_running) throw Error("Profile did not stop");
        }
        return;
    }
    if (keyEnv) {
        const env = {profile, key: keyEnv};
        if (key !== null) await request("/api/env", "PUT", {...env, value: key});
        else await request("/api/env", "DELETE", env, true);
    }
    // A route change can move the credential to another variable; drop the old one.
    for (const name of clearEnv) {
        await request("/api/env", "DELETE", {profile, key: name}, true);
    }
    for (const [key, value] of Object.entries(environment)) {
        await request("/api/env", "PUT", {profile, key, value});
    }
    await request("/api/config" + suffix, "PUT", {config});
    // A native start also recovers a supervisor left down by an interrupted apply.
    await gatewayAction("start");
    for (let i = 0; i < 35; i++) {
        const result = await request("/api/gateway/lifecycle" + suffix + "&desired=running", "PUT");
        if (result.settled && (await status()).gateway_state === "running") return;
        await sleep();
    }
    // Name the state the dashboard reports; it holds no credentials.
    const last = await status().catch(() => ({}));
    const state = Object.entries(last).filter(([name, value]) =>
        name.startsWith("gateway") && ["string", "boolean", "number"].includes(typeof value));
    const started = await request("/api/actions/gateway-start/status?lines=12").catch(() => ({lines: []}));
    throw Error("Profile did not return to running: " + JSON.stringify(Object.fromEntries(state)).slice(0, 600)
        + " start output: " + JSON.stringify((started.lines || []).map(line => String(line).slice(0, 200))));
})().catch(error => { console.error(error.message); process.exitCode = 1; });
"""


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


def slot_container(slot: dict[str, Any]) -> str:
    return container("paperclip", "slot-" + Path(slot["adminTokenFile"]).name[10:])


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
            slot_container(slot),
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
            slot_container(slot),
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


def restart_with(slot: dict[str, Any], request: dict[str, Any]) -> None:
    """Stop a managed gateway, wait for its process to exit, then change and start it."""
    server = container("paperclip", "server")
    for phase in ("stop", "start"):
        if phase == "start":
            wait_for_gateway_exit(slot, request["profile"])
        docker(
            "exec",
            "-i",
            server,
            "node",
            "-e",
            RECONFIGURE,
            data=json.dumps(request | {"phase": phase}),
            reason=True,
        )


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
    seed_roles = {agent_id: role for role, agent_id in seeded.items()}
    default = directory.parent / "model-key"
    default_key = default.read_text().strip() if default.is_file() else None
    for agent in api.call(f"/api/companies/{policy['companyId']}/agents"):
        adapter = agent.get("adapterConfig") or {}
        if not adapter.get("managedProfile") or agent["lifecycleState"] == "terminated":
            continue
        role = seed_roles.get(agent["id"])
        if role in routes and role not in ("lead", "default"):
            apply_agent(directory, agent, routes[role], keys.get(role), assigned=True)
        elif default_changed or agent["id"] in applied:
            apply_agent(
                directory, agent, routes["default"], default_key, assigned=False
            )
