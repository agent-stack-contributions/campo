"""Give hosted tool keys only to the profiles that hold a staffing grant."""

import hashlib
import json
from pathlib import Path
from typing import Any

from control_plane.sandbox import (
    codex_profile,
    hermes_dashboard,
    managed_models,
    project_tools,
    settings,
    staffing,
    team,
    worker_runtime,
)
from control_plane.sandbox.services import container, docker

PLAN = "hosted-tools.json"
WORKERS = "managed-tool-env.json"
LEAD = "lead-tool-env.json"


def addresses(private: Path) -> set[tuple[str, int]]:
    return {
        (tool["address"][0], tool["address"][1])
        for tool in managed_models.read(private / PLAN).values()
    }


def environment(tools: dict[str, Any], agent: dict[str, Any]) -> dict[str, str]:
    env: dict[str, str] = {}
    base, key = project_tools.WORKLOAD_ENV
    for name, tool in tools.items():
        # Never let an identity claim a pool key or a role claim an identity key.
        alias = project_tools.grant_alias(
            tool["grants"], agent, set(tool["identities"])
        )
        if alias is None:
            continue
        url, token = tool["url"], tool["grants"][alias]
        url_var, key_var = project_tools.tool_env(name)
        env.update({url_var: url, key_var: token})
        api = tool.get("probe", {}).get("api")
        if api == "subscription":
            env[url_var.removesuffix("_URL") + "_API"] = api
        if tool["openai"] and base not in env:
            env.update({base: url, key: token})
    return env


def classification(directory: Path, agent: dict[str, Any]) -> dict[str, Any]:
    # Paperclip owns the native hire's metadata. For an older seeded profile,
    # recover its classification from the saved ID, not its name or access role.
    identity = staffing.identity_of(agent)
    role = staffing.role_of(agent)
    seeded = managed_models.seeded_identities(directory).get(agent["id"])
    if identity == "lead" or (identity == "board-secretary" and seeded != identity):
        return {}
    if seeded:
        if identity not in (None, seeded):
            return {}
        identity = seeded
        if role is None:
            roles = staffing.declared_roles(
                managed_models.read(directory / "organization.json")
            )
            role = roles.get(seeded, staffing.PEER_ROLE)
    return {"metadata": {staffing.IDENTITY: identity, staffing.ROLE: role}}


def cli_specs(tools: dict[str, Any], env: dict[str, str]) -> dict[str, Any]:
    specs = {}
    for name, tool in tools.items():
        _, key = project_tools.tool_env(name)
        probe = tool.get("probe", {})
        if key in env and "package" in probe:
            specs[name] = probe | {"key_var": key, "url": tool["url"]}
    return specs


def apply_cli(cid: str, uid: str, profile: str, specs: dict[str, Any]) -> None:
    docker(
        "exec",
        "-i",
        "--user",
        uid,
        cid,
        "/opt/hermes/.venv/bin/python",
        "-I",
        "-c",
        Path(codex_profile.__file__).read_text(),
        "/opt/data/profiles/" + profile,
        "apply",
        data=json.dumps(specs),
        reason=True,
        timeout=max(90, 240 * len(specs) + 10),
    )


def apply_worker(
    directory: Path, agent: dict[str, Any], tools: dict[str, Any] | None = None
) -> None:
    if tools is None:
        tools = managed_models.read(directory.parent / PLAN)
    marker = directory / WORKERS
    applied = managed_models.read(marker)
    agent_id = agent["id"]
    previous = applied.get(agent_id, {})
    if not tools and not previous:
        return
    env = environment(tools, classification(directory, agent))
    if not env and not previous:
        return
    digest = hashlib.sha256(json.dumps(env, sort_keys=True).encode()).hexdigest()
    specs = cli_specs(tools, env)
    env_changed = previous.get("digest") != digest
    if not env_changed and not specs and not previous.get("cli"):
        return
    if agent["lifecycleState"] != "ready":
        raise RuntimeError(
            "Wait for the managed worker to become ready before changing tool grants."
        )
    slot = managed_models.slot_for(directory, agent)
    old_names = set(previous.get("names", []))
    # Keep both name sets until the Dashboard batch and gateway restart succeed.
    # An interrupted PUT must still be found if the next apply drops that grant.
    cli_managed = bool(specs or previous.get("cli"))
    profile = "paperclip-" + agent_id
    applied[agent_id] = {"names": sorted(old_names | env.keys()), "cli": cli_managed}
    settings.atomic_json(marker, applied)
    with worker_runtime.worker_running(directory, agent):
        if cli_managed:
            apply_cli(
                hermes_dashboard.slot_container(slot),
                hermes_dashboard.slot_uid(slot),
                profile,
                specs,
            )
        if env_changed:
            managed_models.restart_with(
                slot,
                {
                    "profile": profile,
                    "environment": env,
                    "clearEnv": sorted(old_names - env.keys()),
                },
            )
    if env:
        applied[agent_id] = {"names": sorted(env), "digest": digest, "cli": bool(specs)}
    else:
        applied.pop(agent_id)
    settings.atomic_json(marker, applied)


def apply_lead(private: Path, tools: dict[str, Any]) -> None:
    # The standing lead predates managed slots and has no slot Dashboard.
    from control_plane.sandbox import lead_access
    from control_plane.sandbox.install import PROFILE

    marker = private / LEAD
    previous = managed_models.read(marker)
    old_names = set(previous.get("names", []))
    env = environment(tools, {"metadata": {staffing.IDENTITY: "lead"}})
    specs = cli_specs(tools, env)
    cli_managed = bool(specs or previous.get("cli"))
    if not old_names and not env and not cli_managed:
        return
    settings.atomic_json(
        marker,
        {"names": sorted(old_names | env.keys()), "pending": True, "cli": cli_managed},
    )
    if cli_managed:
        apply_cli(container("hermes", PROFILE), "hermes", PROFILE, specs)
    # A model or Board apply can rewrite the lead profile. Reapply these values
    # via the same native env helpers used for the lead's Forgejo credential.
    changed = lead_access.profile_env(dict.fromkeys(old_names - env.keys()) | env)
    if changed.strip() == "true" or previous.get("pending"):
        lead_access.restart_profile()

    settings.atomic_json(marker, {"names": sorted(env), "cli": bool(specs)})


def reconcile(private: Path, request: dict[str, Any]) -> None:
    """Apply the current declarations, including explicit removal on reapply."""
    from control_plane.sandbox import install

    path = private / PLAN
    tools = request.get("hosted_tools", {})
    if not tools and not path.is_file():
        return
    directory = private / "team"
    with team.deployment_lock(private):
        policy = managed_models.read(directory / team.POLICY)
        api = team.paperclip_owner(directory, policy) if policy else None
        if api is not None:
            managed_models.require_idle(api, policy["companyId"])
        # Keep the new allowlist on disk so a failed reload or partial delivery
        # is retried even when the new plan removed every tool.
        settings.atomic_json(path, tools)
        install.rewrite_firewall(private)
        if api is not None:
            for agent in api.call(f"/api/companies/{policy['companyId']}/agents"):
                if (
                    managed_models.is_managed(agent)
                    and agent["lifecycleState"] != "terminated"
                ):
                    apply_worker(directory, agent, tools)
            apply_lead(private, tools)
        if not tools:
            path.unlink()
