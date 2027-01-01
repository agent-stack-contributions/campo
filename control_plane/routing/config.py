"""Parse the sandbox `routing:` block.

The YAML owns the routing pools, the catalog they draw on, the cooldown
defaults, the escalation deadline and the provider-limit recovery switch.
Seniority and the fixed model stay in Paperclip metadata, so no agent ID, name or
identity appears here.
"""

import json
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Protocol

from control_plane import ownership as ownership_policy
from control_plane.common import constants, model_routes, yaml_io
from control_plane.routing import readings

STAGED = "routing.json"
POOL = "pool:"
TIER = "tier:"
TIERS = constants.SENIORITIES
DEFAULT_TIER = "standard"
# Default concurrent open-ticket caps (`todo` + `in_progress`) per seniority:
# junior=1 serializes newer or lower-tier models to bound rework and review load;
# standard/senior=3 allows small parallel queues without starving other pool members.
# Re-test `tests/test_routing_config.py` and `tests/test_routing_selector.py` if changed.
DEFAULT_MAX_OPEN = {"junior": 1, "standard": 3, "senior": 3}
# Provider quota and escalation defaults:
# - 30 min initial cooldown clears short burst/rate-limit windows without stalling a
#   healthy pool; shorter risks repeat 429s, longer delays recovery.
# - 168 h (7 d) max cooldown matches weekly subscription quota windows and bounds the
#   heartbeat-run lookback; raising it increases scan volume toward the 5,000-run cap.
# - 4 h escalation waits out transient bursts before paging the Lead; shorter pages on
#   routine burst cooldowns, longer delays unblocking a stalled pool.
# Re-test `tests/test_routing_config.py`, `tests/test_routing_availability.py`, and
# `tests/test_routing_router.py` before changing these defaults.
DEFAULT_COOLDOWN_MINUTES = 30
DEFAULT_MAX_HOURS = 168
DEFAULT_ESCALATE_AFTER_HOURS = 4
MAX_COOLDOWN_MINUTES = 60 * 24 * 7
MAX_MAX_HOURS = 24 * 365
# A label name is at most 48 characters, which bounds a pool name to 43.
MAX_POOL_LENGTH = 48 - len(POOL)
POOL_LABEL_COLOR = "#4f46e5"
TIER_LABEL_COLOR = "#0e7490"
POOLED_FALLBACK = "a pooled model cannot fall back; the pool is the fallback"


class Api(Protocol):
    """The part of the Paperclip client that label sync needs."""

    def call(
        self,
        path: str,
        body: dict[str, Any] | None = None,
        *,
        method: str | None = None,
        form: bool = False,
    ) -> Any: ...


def parse(
    value: object,
    catalog: object,
    identities: set[str],
    directory: Path,
    *,
    connections: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """The validated `routing:` block, or None when the deployment has none.

    `catalog` is the `models` mapping and `identities` the model assignments that
    share its namespace. No identity, agent ID or name appears in the pools.
    """
    if value is None:
        return None
    raw = yaml_io.mapping(
        value,
        {
            "enabled",
            "pools",
            "cooldown",
            "escalate_after_hours",
            "recovery",
            "ownership",
            "allowance",
        },
        "routing",
    )
    enabled = raw.get("enabled", True)
    if type(enabled) is not bool:
        raise ValueError("routing.enabled must be true or false.")
    # False leaves provider-limit holds with the Board owner.
    recovery = raw.get("recovery", True)
    if type(recovery) is not bool:
        raise ValueError("routing.recovery must be true or false.")
    pools = pool_settings(raw.get("pools", {}), catalog, identities, enabled)
    ownership = ownership_policy.parse(raw.get("ownership"))
    cooldown = cooldown_settings(raw.get("cooldown", {}))
    hours = raw.get("escalate_after_hours", DEFAULT_ESCALATE_AFTER_HOURS)
    if type(hours) is not int or not 1 <= hours <= cooldown["max_hours"]:
        raise ValueError(
            "routing.escalate_after_hours must be an integer between 1 and "
            f"{cooldown['max_hours']}."
        )
    if enabled and not pools:
        raise ValueError("routing.enabled needs at least one pool.")
    mapped = groups(pools, catalog, directory, connections=connections)
    extra = {}
    if "allowance" in raw:
        extra["allowance"] = readings.settings(raw["allowance"], set(mapped.values()))
    return {
        **extra,
        "enabled": enabled,
        "recovery": recovery,
        "pools": pools,
        "cooldown": cooldown,
        "escalate_after_hours": hours,
        "groups": mapped,
        "local": local(pools, catalog, directory, connections=connections),
        "labels": labels(pools) if enabled else [],
        **({"ownership": ownership} if ownership is not None else {}),
    }


def pool_settings(
    value: object, catalog: object, identities: set[str], enabled: bool
) -> dict[str, Any]:
    """Validate the pools, and reject a pooled model that falls back.

    Rejecting a fallback is opt-in: it only applies while `routing.enabled`,
    so a sandbox that turns routing off keeps today's behaviour even when one
    of its pooled entries still declares a fallback.
    """
    if not isinstance(value, dict):
        raise ValueError("Invalid routing.pools mapping (not a mapping)")
    catalog = catalog if isinstance(catalog, dict) else {}
    if value and not catalog:
        raise ValueError("routing pools need a models mapping.")
    pools = {
        pool_name(name, identities): pool(name, item, catalog)
        for name, item in value.items()
    }
    if enabled:
        for item in pools.values():
            for alias in item["models"]:
                if "fallback" in catalog[alias]:
                    raise ValueError(POOLED_FALLBACK)
    return pools


def pool_name_of(name: object, label: str) -> str:
    """A reference to a pool by name, as another block (`delivery:`) writes it."""
    if not isinstance(name, str) or not constants.SLUG.fullmatch(name):
        raise ValueError(f"{label} must be a routing pool name (a lowercase slug).")
    return name


def require_pool(name: object, routing: object) -> None:
    """`delivery.reviewer_pool` must name a pool of an enabled routing block."""
    if not name:
        raise ValueError("delivery.reviewer_pool is required while delivery is enabled")
    if not isinstance(routing, dict) or not routing.get("enabled"):
        raise ValueError("delivery.reviewer_pool needs routing.enabled: true")
    if name not in routing.get("pools", {}):
        raise ValueError(f"delivery.reviewer_pool {name} is not a routing pool")


def pool_name(name: object, identities: set[str]) -> str:
    """A pool name is a role slug that no identity already uses."""
    if not isinstance(name, str) or not constants.SLUG.fullmatch(name):
        raise ValueError("routing pool names must be lowercase role slugs.")
    if len(name) > MAX_POOL_LENGTH:
        raise ValueError(
            f"routing pool names must be at most {MAX_POOL_LENGTH} characters."
        )
    if name in identities:
        raise ValueError(
            f"The routing pool {name} is also an assignment; rename one of them."
        )
    return name


def pool(name: str, value: object, catalog: dict[str, Any]) -> dict[str, Any]:
    raw = yaml_io.mapping(
        value,
        {"models", "standby", "default_tier", "max_open"},
        f"routing pool {name}",
    )
    names = raw.get("models")
    if (
        not isinstance(names, list)
        or not names
        or not all(isinstance(alias, str) for alias in names)
        or len(set(names)) != len(names)
    ):
        raise ValueError(f"routing pool {name} needs a list of distinct models.")
    for alias in names:
        if alias not in catalog:
            raise ValueError(
                f"routing pool {name} names {alias}, which is not in models."
            )
    tier = raw.get("default_tier", DEFAULT_TIER)
    if tier not in TIERS:
        raise ValueError(
            f"routing pool {name} default_tier must be one of {', '.join(TIERS)}."
        )
    return {
        "models": list(names),
        "standby": standby(raw.get("standby"), name, catalog, names),
        "default_tier": tier,
        "max_open": max_open(name, raw.get("max_open", {})),
    }


def standby(
    value: object, name: str, catalog: dict[str, Any], primary: list[str]
) -> str:
    """An optional standby model for a pool, or "" when none is declared.

    The standby is a distinct catalog model (its own identity and model
    binding) that work routes to when every primary member of the pool is
    unavailable. It must be a catalog key that is not already a primary model,
    so a standby never silently swaps a primary's model.
    """
    if value is None:
        return ""
    if not isinstance(value, str) or value not in catalog:
        raise ValueError(f"routing pool {name} standby must name a model in models.")
    if value in primary:
        raise ValueError(
            f"routing pool {name} standby {value} is already a primary model."
        )
    return value


def max_open(name: str, value: object) -> dict[str, int]:
    raw = yaml_io.mapping(value, set(TIERS), f"routing pool {name} max_open")
    limits = dict(DEFAULT_MAX_OPEN)
    for tier, limit in raw.items():
        yaml_io.integer(limit, 0, 99, f"routing pool {name} max_open {tier}")
        limits[tier] = limit
    return limits


def cooldown_settings(value: object) -> dict[str, int]:
    raw = yaml_io.mapping(value, {"default_minutes", "max_hours"}, "routing.cooldown")
    minutes = raw.get("default_minutes", DEFAULT_COOLDOWN_MINUTES)
    yaml_io.integer(
        minutes, 1, MAX_COOLDOWN_MINUTES, "routing.cooldown.default_minutes"
    )
    hours = raw.get("max_hours", DEFAULT_MAX_HOURS)
    yaml_io.integer(hours, 1, MAX_MAX_HOURS, "routing.cooldown.max_hours")
    if minutes > hours * 60:
        raise ValueError(
            "routing.cooldown.default_minutes must be at most max_hours in minutes"
        )
    return {"default_minutes": minutes, "max_hours": hours}


def _aliases(pools: dict[str, Any]) -> set[str]:
    """Every primary and standby model a pool draws on."""
    out: set[str] = set()
    for item in pools.values():
        out.update(item["models"])
        if item.get("standby"):
            out.add(item["standby"])
    return out


def _load_connections() -> dict[str, Any]:
    file = constants.xdg_config_dir() / "connections.yml"
    try:
        raw = yaml_io.read_yaml(file)
    except FileNotFoundError:
        return {}
    if not isinstance(raw, dict):
        return {}
    raw_conns = raw.get("connections", {})
    if not isinstance(raw_conns, dict):
        raise ValueError("Campo host connections must be a mapping.")
    return {
        name: model_routes.connection(value, file.parent)
        for name, value in raw_conns.items()
    }


def groups(
    pools: dict[str, Any],
    catalog: object,
    directory: Path,
    *,
    connections: dict[str, Any] | None = None,
) -> dict[str, str]:
    """Map every pooled model to the quota share its credential draws on."""
    aliases = sorted(_aliases(pools))
    if not isinstance(catalog, dict) or not aliases:
        return {}
    needs_conn = any(
        isinstance(catalog.get(alias), dict) and "connection" in catalog[alias]
        for alias in aliases
    )
    resolved_conns = (
        connections
        if connections is not None
        else (_load_connections() if needs_conn else {})
    )
    return {
        alias: model_routes.quota_group(
            model_routes.resolve_model(
                model_routes.entry(catalog, alias), directory, resolved_conns
            )
        )
        for alias in aliases
    }


def local(
    pools: dict[str, Any],
    catalog: object,
    directory: Path,
    *,
    connections: dict[str, Any] | None = None,
) -> dict[str, str]:
    """Map each pooled model without a key file to the URL the router probes.

    A Claude subscription route and a keyed route have a quota, which the
    availability ledger tracks from failed runs. Only a keyless route is a
    local endpoint, and its base URL is the one the guest reaches it on.
    """
    aliases = sorted(_aliases(pools))
    if not isinstance(catalog, dict) or not aliases:
        return {}
    needs_conn = any("connection" in catalog[alias] for alias in aliases)
    resolved_conns = (
        connections
        if connections is not None
        else (_load_connections() if needs_conn else {})
    )
    out: dict[str, str] = {}
    for alias in aliases:
        route = model_routes.resolve_model(
            model_routes.entry(catalog, alias), directory, resolved_conns
        )
        if route.get("transport") == model_routes.CLAUDE or route.get("api_key_file"):
            continue
        protocol, host, port = model_routes.address(route, guest=True)
        out[alias] = f"{protocol}://{host}:{port}/v1"
    return out


def labels(pools: dict[str, Any]) -> list[str]:
    """The native labels that address a ticket to a pool, and the tiers."""
    return sorted([POOL + name for name in pools] + [TIER + tier for tier in TIERS])


def apply(api: Api, company: str, routing: object) -> list[str]:
    """Create the pool and tier labels a parsed `routing:` block declares.

    The guest calls this from its apply, so an apply creates the labels and a
    second apply adds nothing. A sandbox with no routing, or with routing
    disabled, creates nothing. Returns the labels created, for the log line.
    """
    if not isinstance(routing, dict) or not routing.get("enabled"):
        return []
    return ensure(api, company, routing.get("labels", ()))


def ensure(api: Api, company: str, names: Sequence[str]) -> list[str]:
    """Create the labels that are missing and return them. Idempotent.

    A second create for one name is an internal error from the labels API, so
    the existing names are read first.
    """
    existing = {row["name"] for row in api.call(f"/api/companies/{company}/labels")}
    missing = [name for name in names if name not in existing]
    for name in missing:
        color = POOL_LABEL_COLOR if name.startswith(POOL) else TIER_LABEL_COLOR
        api.call(f"/api/companies/{company}/labels", {"name": name, "color": color})
    return missing


def stage(directory: Path, routing: object) -> Path | None:
    """Write the router's settings for the reconciler, or remove them.

    The file holds pools, cooldown defaults and probe URLs: no secret and no
    agent ID. Routing absent or disabled removes it, and the unit then carries
    no `--routing`, so the router phase is off.
    """
    path = directory / STAGED
    if not isinstance(routing, dict) or not routing.get("enabled"):
        path.unlink(missing_ok=True)
        return None
    yaml_io.atomic_write_text(path, json.dumps(routing, sort_keys=True), mode=0o600)
    return path
