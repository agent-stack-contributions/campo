"""Resolve operator-owned model connections and sandbox model selections."""

from pathlib import Path
from typing import Any

from control_plane.common.constants import SLUG, SLUG_MAX_LENGTH
from control_plane.common.model_routes import (
    BEHAVIOR as BEHAVIOR,
)
from control_plane.common.model_routes import (
    CLAUDE as CLAUDE,
)
from control_plane.common.model_routes import (
    CONNECTION as CONNECTION,
)
from control_plane.common.model_routes import (
    DEFAULT_EXTRA_USAGE as DEFAULT_EXTRA_USAGE,
)
from control_plane.common.model_routes import (
    EFFORTS as EFFORTS,
)
from control_plane.common.model_routes import (
    EXTRA_USAGE as EXTRA_USAGE,
)
from control_plane.common.model_routes import (
    HOST as HOST,
)
from control_plane.common.model_routes import (
    LAN as LAN,
)
from control_plane.common.model_routes import (
    LOCAL as LOCAL,
)
from control_plane.common.model_routes import (
    QUOTA_GROUP as QUOTA_GROUP,
)
from control_plane.common.model_routes import (
    TRANSPORTS as TRANSPORTS,
)
from control_plane.common.model_routes import (
    address as address,
)
from control_plane.common.model_routes import (
    behavior as behavior,
)
from control_plane.common.model_routes import (
    check_route as check_route,
)
from control_plane.common.model_routes import (
    connection as connection,
)
from control_plane.common.model_routes import (
    entry as entry,
)
from control_plane.common.model_routes import (
    origin as origin,
)
from control_plane.common.model_routes import (
    quota_group as quota_group,
)
from control_plane.common.model_routes import (
    resolve_model as resolve_model,
)
from control_plane.sandbox import settings, staffing

KEY_ENV = "CAMPO_MODEL_API_KEY"
ASSIGNED_KEY_ENV = "CAMPO_ASSIGNED_MODEL_API_KEY"
# The Board Secretary has no organization seed entry; the board creates it.
SECRETARY = "board-secretary"
PROVIDER = "campo-gateway"
# A Claude subscription runs through the Hermes DirectSDK plugin and the unmodified Claude
# Code CLI. The connection names the host's HTTP CONNECT egress proxy, and api_key_file
# holds the operator's own `claude setup-token` OAuth token.
CLAUDE_PROVIDER = "claude-subscription-directsdk-experimental"
OAUTH_TOKEN_ENV = "CLAUDE_CODE_OAUTH_TOKEN"  # noqa: S105 -- a variable name


class CatalogAliasError(ValueError):
    """A model catalog key cannot be used by the staffing command."""

    def __init__(self, alias: object, known: dict[Any, Any] | None = None) -> None:
        self.alias = alias
        if isinstance(alias, str):
            suggestion = _suggest_catalog_alias(alias, known)
            self.suggestion = suggestion
            message = (
                f"Model catalog key {alias!r} must use lowercase letters, digits or "
                f"hyphens (1 to {SLUG_MAX_LENGTH} characters); use {suggestion!r} instead."
            )
        else:
            self.suggestion = _suggest_catalog_alias(str(alias).lower(), known)
            message = (
                f"Model catalog key {alias!r} is not a string. Quote the key as "
                f"{self.suggestion!r} so YAML reads it as text, then apply the slug rule."
            )
        super().__init__(message)


def _suggest_catalog_alias(alias: str, known: dict[Any, Any] | None = None) -> str:
    """Suggest a valid, unused key without introducing a second validation rule."""
    candidate = "".join(
        char if char.isascii() and (char.isalnum() or char == "-") else "-"
        for char in alias.lower()
    )
    candidate = "-".join(part for part in candidate.split("-") if part)
    candidate = candidate[:SLUG_MAX_LENGTH].rstrip("-")
    preferred = candidate if SLUG.fullmatch(candidate) else "model"
    return _unique_alias(preferred, known or {})


def validate_catalog_aliases(catalog: dict[Any, Any]) -> None:
    """Check catalog keys with the same rule that staffing uses for model slugs."""
    for alias in catalog:
        try:
            staffing.slug(alias, "model catalog key")
        except ValueError:
            raise CatalogAliasError(alias, catalog) from None


def host_connection(value: object, directory: Path) -> dict[str, Any]:
    from control_plane.sandbox.tool_probe import POLICY, ProbeError, release

    raw = settings.mapping(value, CONNECTION | POLICY, "host connection")
    policy = {field: raw[field] for field in POLICY.intersection(raw)}
    if "min_litellm_version" in policy:
        try:
            release(policy["min_litellm_version"])
        except ProbeError as error:
            raise ValueError(str(error)) from None
    if (
        "fail_closed_budget_enforcement" in policy
        and type(policy["fail_closed_budget_enforcement"]) is not bool
    ):
        raise ValueError("fail_closed_budget_enforcement must be true or false.")
    return (
        connection({k: v for k, v in raw.items() if k not in policy}, directory)
        | policy
    )


def fallback(
    alias: str,
    catalog: dict[str, Any],
    primary: dict[str, Any],
    directory: Path,
    connections: dict[str, Any],
) -> str | dict[str, Any]:
    """The model Hermes switches to when the primary model is unavailable.

    A Claude fallback is its model ID. Any other fallback is its own route.
    """
    target = catalog[alias].get("fallback")
    if not isinstance(target, str) or target not in catalog or target == alias:
        raise ValueError(f"models.{alias}.fallback must name another declared model.")
    backup = resolve_model(entry(catalog, target), directory, connections)
    if "fallback" in catalog[target]:
        raise ValueError(f"models.{target} is a fallback and can't name its own.")
    if CLAUDE in (primary["transport"], backup["transport"]):
        # Hermes switches the model inside the same provider. Both entries must use the
        # Claude plugin through one proxy and token, so the fallback needs no credential
        # or route of its own.
        if (
            primary["transport"] != CLAUDE
            or backup["transport"] != CLAUDE
            or address(primary, guest=False) != address(backup, guest=False)
            or primary.get("api_key_file") != backup.get("api_key_file")
        ):
            raise ValueError(
                f"models.{alias}.fallback must be a claude_subscription model with "
                "the same port and api_key_file."
            )
        name: str = backup["name"]
        return name
    # Hermes builds the fallback's own client from its base_url and key_env. A role
    # carries one credential, so only a primary without a key gets another route as
    # fallback: the key then goes to the fallback alone, never to the primary.
    if primary.get("api_key_file"):
        raise ValueError(
            f"models.{alias} has an api_key_file, so its fallback must be a "
            "claude_subscription model."
        )
    return route_only(backup)


def route_only(model: dict[str, Any]) -> dict[str, Any]:
    """A fallback route. Hermes keeps the primary's reasoning effort after a switch."""
    keys = ("name", "transport", "endpoint", "port", "api_key_file")
    return {key: model[key] for key in keys if key in model}


def saved_route(value: object, directory: Path) -> dict[str, Any]:
    """Check a resolved route from saved state, which carries its fallback."""
    if not isinstance(value, dict):
        return resolve_model(value, directory, {})
    route = resolve_model(
        {key: item for key, item in value.items() if key != "fallback"}, directory, {}
    )
    backup = value.get("fallback")
    if isinstance(backup, dict):
        target = resolve_model(backup, directory, {})
        if CLAUDE in (route["transport"], target["transport"]) or (
            "api_key_file" in route
        ):
            raise ValueError(
                "A saved fallback route needs a primary without api_key_file, and "
                "neither may be claude_subscription."
            )
        route["fallback"] = route_only(target)
    elif "fallback" in value:
        behavior({"name": backup})
        if route["transport"] != CLAUDE:
            raise ValueError(
                "A saved fallback model ID applies to claude_subscription only."
            )
        route["fallback"] = backup
    return route


def model_plan(conf: dict[str, Any], directory: Path) -> dict[str, Any]:
    if "model" in conf:
        raise ValueError(
            "Single model setting was removed; declare models and default_model instead."
        )
    if "models" not in conf:
        if conf.keys() & {"default_model", "agent_models"}:
            raise ValueError("default_model and agent_models require a models mapping.")
        return {}
    catalog = conf["models"]
    if not isinstance(catalog, dict) or not catalog:
        raise ValueError("models must be a non-empty mapping.")
    validate_catalog_aliases(catalog)
    choices = conf.get("agent_models", {})
    peer_ids = {peer["id"] for peer in conf.get("organization", {}).get("peers", [])}
    pools = staffing.role_pools(conf)
    allowed = (
        {"lead"} | peer_ids | ({SECRETARY} if conf.get("board") else set()) | pools
    ) - {"default"}
    selections = settings.mapping(
        choices,
        allowed,
        "agent_models (use lead, a peer ID, a role pool or, with the board, board-secretary)",
    )
    if "lead" in peer_ids and "lead" in selections:
        raise ValueError(
            "The lead and a seeded peer have the same model assignment ID."
        )
    default = conf.get("default_model")
    if not all(
        isinstance(alias, str) and alias in catalog
        for alias in [default, *choices.values()]
    ):
        raise ValueError(
            "Choose declared models for the default and agent assignments."
        )
    aliases = sorted(catalog)
    configured = (
        settings.host_settings()
        if any(
            isinstance(catalog[alias], dict) and "connection" in catalog[alias]
            for alias in aliases
        )
        else {}
    )
    connections = configured.get("connections", {})
    selected = {
        alias: resolve_model(entry(catalog, alias), directory, connections)
        for alias in aliases
    }
    for alias, model in selected.items():
        if isinstance(catalog[alias], dict) and "fallback" in catalog[alias]:
            model["fallback"] = fallback(alias, catalog, model, directory, connections)
    return {
        "model": selected[default],
        "agent_models": {
            role: selected[alias] for role, alias in sorted(choices.items())
        },
        # Every declared catalog alias is staged as a route of its own, so
        # `staff add --model <catalog-key>` settles a teammate onto the alias
        # instead of only the role assignments (`staffing.settle` pushes
        # that catalog route). Catalog aliases and role assignments stay distinct.
        "catalog": {alias: selected[alias] for alias in aliases},
    }


def assignments(config: dict[str, Any]) -> dict[str, dict[str, Any]]:
    if not config.get("model"):
        return {}
    return {"default": config["model"], **config.get("agent_models", {})}


def catalog(config: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Staged routes by catalog alias, as `model_plan` resolved them."""
    return config.get("catalog") or {}


def catalog_route_key(alias: str, assigned: dict[str, Any]) -> str:
    # Catalog aliases are slugs when hired; the separator cannot occur in one.
    return f"catalog:{alias}" if alias in assigned else alias


def key_env(model: dict[str, Any], default: str) -> str:
    """The environment name that carries the selected model's credential."""
    return OAUTH_TOKEN_ENV if model.get("transport") == CLAUDE else default


def public(model: dict[str, Any]) -> dict[str, Any]:
    result = {key: value for key, value in model.items() if key != "api_key_file"}
    if isinstance(model.get("fallback"), dict):
        result["fallback"] = public(model["fallback"])
    return result


def with_fallback(
    config: dict[str, Any], model: dict[str, Any], key_env: str | None, *, guest: bool
) -> None:
    """Set or clear Hermes's native fallback model for this route."""
    backup = model.get("fallback")
    if isinstance(backup, dict):
        protocol, host, port = address(backup, guest=guest)
        native = {
            "provider": "custom",
            "model": backup["name"],
            "base_url": f"{protocol}://{host}:{port}/v1",
        }
        if backup["transport"] == "responses":
            native["api_mode"] = "codex_responses"
        if key_env:
            native["key_env"] = key_env
        config["fallback_model"] = native
    elif backup:
        config["fallback_model"] = {"provider": CLAUDE_PROVIDER, "model": backup}
    else:
        config.pop("fallback_model", None)


def primary_key_env(model: dict[str, Any], key_env: str | None) -> str | None:
    """With a fallback route, the role's key is the fallback's: the primary has none."""
    return None if isinstance(model.get("fallback"), dict) else key_env


def render(
    config: dict[str, Any], model: dict[str, Any], key_env: str | None, *, guest: bool
) -> dict[str, Any]:
    protocol, host, port = address(model, guest=guest)
    url = f"{protocol}://{host}:{port}/v1"
    current = config.get("model", {})
    current = current.copy() if isinstance(current, dict) else {}
    providers = config.get("providers", {}).copy()
    providers.pop(PROVIDER, None)
    for field in (
        "provider",
        "base_url",
        "key_env",
        "api_mode",
        "api_key",
        "context_length",
    ):
        current.pop(field, None)
    current["default"] = model["name"]
    own_key = primary_key_env(model, key_env)
    plugins = config.get("plugins", {})
    plugins = plugins.copy() if isinstance(plugins, dict) else {}
    if model.get("transport") == CLAUDE:
        # The plugin reads its token from the profile environment (OAUTH_TOKEN_ENV).
        current["provider"] = CLAUDE_PROVIDER
        entries = dict(plugins.get("entries") or {})
        entry = dict(entries.get(CLAUDE_PROVIDER) or {})
        entry["settings"] = dict(entry.get("settings") or {}) | {
            "upstream_proxy": f"http://{host}:{port}",
            "extra_usage": model.get("extra_usage", DEFAULT_EXTRA_USAGE),
            "claude_code_telemetry": False,
        }
        entries[CLAUDE_PROVIDER] = entry
        plugins["entries"] = entries
    elif model.get("transport") == "responses":
        provider = {"name": PROVIDER, "api": url, "api_mode": "codex_responses"}
        if own_key:
            provider["key_env"] = own_key
        providers[PROVIDER] = provider
        current["provider"] = PROVIDER
    else:
        current.update(provider="custom", base_url=url)
        if own_key:
            current["key_env"] = own_key
    if "context_window" in model:
        current["context_length"] = model["context_window"]
    agent = config.get("agent", {}).copy()
    agent.pop("reasoning_effort", None)
    if "reasoning_effort" in model:
        agent["reasoning_effort"] = model["reasoning_effort"]
    result = config | {"model": current, "agent": agent}
    with_fallback(result, model, key_env, guest=guest)
    if plugins:
        result["plugins"] = plugins
    if providers:
        result["providers"] = providers
    else:
        result.pop("providers", None)
    return result


def delivery_request(
    config: dict[str, Any], model_keys: dict[str, str | None] | None
) -> dict[str, Any]:
    """Send model routes without host file paths; their values travel over stdin."""
    model = config.get("model")
    public_model = public(model) if model else None
    selections = config.get("agent_models")
    staged = catalog(config)
    model_request = (
        {
            "agent_models": {role: public(route) for role, route in selections.items()},
            "model_keys": model_keys or {},
        }
        if selections is not None
        else {}
    )
    if staged:
        model_request["catalog"] = {
            alias: public(route) for alias, route in staged.items()
        }
    return {"model": public_model, **model_request}


def _unique_alias(preferred: str, known: dict[Any, Any]) -> str:
    base = preferred if SLUG.fullmatch(preferred) else "model"
    candidate, suffix = base, 2
    while candidate in known:
        ending = f"-{suffix}"
        stem = base[: SLUG_MAX_LENGTH - len(ending)].rstrip("-")
        candidate = f"{stem}{ending}"
        suffix += 1
    return candidate


def _alias_for(route: dict[str, Any], preferred: str, known: dict[str, Any]) -> str:
    for alias in sorted(known):
        if known[alias] == route:
            return alias
    alias = _unique_alias(preferred, known)
    known[alias] = dict(route)
    return alias


def _fallback_alias(
    alias: str, item_entry: dict[str, Any], known: dict[str, Any]
) -> str:
    fb = item_entry["fallback"]
    if isinstance(fb, str):
        for target in sorted(known):
            candidate = known[target]
            if (
                target != alias
                and "fallback" not in candidate
                and candidate.get("transport") == CLAUDE
                and candidate.get("name") == fb
                and candidate.get("port") == item_entry.get("port")
                and candidate.get("endpoint") == item_entry.get("endpoint")
                and candidate.get("api_key_file") == item_entry.get("api_key_file")
            ):
                return target
        target = _unique_alias(f"{alias}-fallback", known)
        known[target] = {k: v for k, v in item_entry.items() if k != "fallback"} | {
            "name": fb
        }
        return target
    for target in sorted(known):
        candidate = known[target]
        if (
            target != alias
            and "fallback" not in candidate
            and route_only(candidate) == fb
        ):
            return target
    target = _unique_alias(f"{alias}-fallback", known)
    known[target] = dict(fb)
    return target


def export_models(config: dict[str, Any]) -> None:
    """Rewrite resolved `model`/`catalog`/`agent_models` into `models`/`default_model`."""
    if "model" not in config:
        return
    known: dict[str, Any] = {
        alias: dict(route) for alias, route in config.get("catalog", {}).items()
    }
    default_alias = _alias_for(config["model"], "default", known)
    agent_aliases = {
        role: _alias_for(route, role, known)
        for role, route in sorted(config.get("agent_models", {}).items())
    }
    for alias in sorted(known):
        if "fallback" in known[alias]:
            known[alias]["fallback"] = _fallback_alias(alias, known[alias], known)
    for field in ("model", "catalog", "agent_models"):
        config.pop(field, None)
    config["models"] = known
    config["default_model"] = default_alias
    if agent_aliases:
        config["agent_models"] = agent_aliases
