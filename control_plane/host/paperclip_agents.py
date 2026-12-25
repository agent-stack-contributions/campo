"""Sync Paperclip agent routing metadata and validate routing quota groups.

Campo's pull-request review router (`control_plane.routing.availability`) skips
any pooled agent whose Paperclip metadata lacks `campoModel`, or whose model
name is missing from `routing.json`'s `groups` map. Running this sync during
`campo host apply` and checking quota groups in `campo host doctor` keeps
connected-host review pools working out of the box without manual API patches.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

from control_plane.clients.paperclip import Call, paperclip_owner
from control_plane.common.constants import CheckResult
from control_plane.host.delivery import default_routing_path
from control_plane.host.zulip_paperclip import resolve_owner_credentials

if TYPE_CHECKING:
    from control_plane.host.config import HermesProfile, HostConfig


def _load_routing_groups(path: Path) -> dict[str, str] | None:
    """Return `{model: quota_group}` from a routing JSON file, or None if unavailable."""
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    raw_groups = data.get("groups") if isinstance(data, dict) else None
    if not isinstance(raw_groups, dict):
        return None
    return {
        model: group.strip()
        for model, group in raw_groups.items()
        if isinstance(model, str) and isinstance(group, str) and group.strip()
    }


def _resolve_agent_model(
    profile: HermesProfile,
    current_meta: Mapping[str, Any],
    *,
    routing_groups: Mapping[str, str] | None,
    custom_routing: bool,
) -> str:
    """Pick the `campoModel` alias matching the active routing file when possible."""
    alias = profile.model_key or profile.model.name
    if custom_routing and routing_groups is not None:
        if alias in routing_groups:
            return alias
        existing = current_meta.get("campoModel")
        if isinstance(existing, str) and existing in routing_groups:
            # Preserve a working custom routing.json alias (for example, `codex`
            # instead of a profile model key like `codex-medium`) so applying
            # host YAML never drops an already-routable agent from its pool.
            return existing
    return alias


def _configured_profiles(config: HostConfig) -> list[tuple[HermesProfile, str]]:
    return [
        (profile, profile.paperclip.agent_id)
        for profile in config.hermes.profiles
        if profile.paperclip is not None and profile.paperclip.agent_id
    ]


def sync_paperclip_agent_metadata(
    config: HostConfig, call: Call
) -> list[dict[str, Any]]:
    """Ensure every linked Paperclip agent carries routing metadata matching host YAML."""
    profiles = _configured_profiles(config)
    if not profiles:
        return []
    custom_routing = config.delivery.routing_file is not None
    routing_path = config.delivery.routing_file or default_routing_path(config)
    routing_groups = _load_routing_groups(routing_path)
    results: list[dict[str, Any]] = []
    for profile, agent_id in profiles:
        path = f"/api/agents/{quote(agent_id, safe='')}"
        agent = call(path)
        raw_meta = agent.get("metadata") if isinstance(agent, dict) else None
        current = dict(raw_meta) if isinstance(raw_meta, dict) else {}
        updated = dict(current)
        # Preserve existing metadata keys (such as `campoSeniority` and custom
        # human identities chosen in Paperclip) while keeping routing keys aligned.
        updated["campoRole"] = profile.role
        existing_identity = current.get("campoIdentity")
        if not isinstance(existing_identity, str) or not existing_identity.strip():
            updated["campoIdentity"] = profile.id
        model = _resolve_agent_model(
            profile,
            current,
            routing_groups=routing_groups,
            custom_routing=custom_routing,
        )
        updated["campoModel"] = model
        if updated != current:
            call(path, {"metadata": updated}, method="PATCH")
            action = "updated"
        else:
            action = "unchanged"
        results.append(
            {
                "profile": profile.id,
                "agent_id": agent_id,
                "action": action,
                "model": model,
            }
        )
    return results


def sync_host_paperclip_agents_if_configured(
    config: HostConfig,
) -> list[dict[str, Any]]:
    """Sync Paperclip agent metadata when delivery and owner credentials are configured."""
    if not config.delivery.enabled or not _configured_profiles(config):
        return []
    creds = resolve_owner_credentials(config)
    if creds is None:
        print(
            "Skipping Paperclip agent metadata sync: set PAPERCLIP_OWNER_EMAIL and "
            "PAPERCLIP_OWNER_PASSWORD (in the environment or delivery.env_file) so "
            "review pools receive `campoModel` automatically."
        )
        return []
    email, password = creds
    origin = f"http://127.0.0.1:{config.paperclip.port}"
    call = paperclip_owner(
        origin, email, password, public_origin=config.paperclip.public_url
    )
    synced = sync_paperclip_agent_metadata(config, call)
    for item in synced:
        print(
            f"Paperclip agent metadata {item['profile']}: "
            f"model={item['model']} action={item['action']}"
        )
    return synced


def _missing_quota_groups(
    pools: Mapping[str, Any], groups: Mapping[str, Any]
) -> list[str]:
    missing: list[str] = []
    for pool_name, pool_cfg in sorted(pools.items()):
        models = pool_cfg.get("models") if isinstance(pool_cfg, dict) else None
        if not isinstance(models, list):
            continue
        for model in models:
            if not isinstance(model, str):
                continue
            group = groups.get(model)
            if isinstance(group, str) and group.strip():
                continue
            entry = f"{pool_name}:{model}"
            if entry not in missing:
                missing.append(entry)
    return missing


def doctor_routing_groups(config: HostConfig) -> list[CheckResult]:
    """Verify every pooled model in the routing file maps to a quota group."""
    if not config.delivery.enabled:
        return []
    path = config.delivery.routing_file or default_routing_path(config)
    if not path.is_file():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return [
            CheckResult(
                "delivery",
                "routing quota groups",
                False,
                f"invalid JSON in {path}: {exc}",
                "Fix the routing JSON syntax or regenerate it with `campo host apply`.",
            )
        ]
    pools = data.get("pools") if isinstance(data, dict) else None
    groups = data.get("groups") if isinstance(data, dict) else None
    if not isinstance(pools, dict) or not isinstance(groups, dict):
        return [
            CheckResult(
                "delivery",
                "routing quota groups",
                False,
                f"{path} must contain object mappings for 'pools' and 'groups'",
                "Add 'pools' and 'groups' mappings matching `campo host apply`'s default.",
            )
        ]
    # `control_plane.routing.availability.unavailable` skips any pooled agent
    # whose `campoModel` is absent from `groups` with "no pooled model in its
    # metadata", stalling pull-request review routing even when agents are idle.
    missing = _missing_quota_groups(pools, groups)
    if missing:
        return [
            CheckResult(
                "delivery",
                "routing quota groups",
                False,
                f"missing quota group mappings for {', '.join(missing)}",
                "Map every pooled model in `routing.json` under `groups` to a non-empty quota group name.",
            )
        ]
    return [
        CheckResult(
            "delivery",
            "routing quota groups",
            True,
            f"all pooled models mapped ({len(groups)} group entries)",
            "",
        )
    ]
