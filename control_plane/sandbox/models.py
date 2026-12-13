"""Resolve operator-owned model connections and sandbox model selections."""

import hashlib
import ipaddress
import re
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from control_plane.sandbox import settings, staffing

HOST = "192.168.5.2"
KEY_ENV = "CAMPO_MODEL_API_KEY"
ASSIGNED_KEY_ENV = "CAMPO_ASSIGNED_MODEL_API_KEY"
# The Board Secretary has no organization seed entry; the board creates it.
SECRETARY = "board-secretary"
PROVIDER = "campo-gateway"
# A Claude subscription runs through the Hermes DirectSDK plugin and the unmodified Claude
# Code CLI. The connection names the host's HTTP CONNECT egress proxy, and api_key_file
# holds the operator's own `claude setup-token` OAuth token.
CLAUDE = "claude_subscription"
CLAUDE_PROVIDER = "claude-subscription-directsdk-experimental"
OAUTH_TOKEN_ENV = "CLAUDE_CODE_OAUTH_TOKEN"  # noqa: S105 -- a variable name
TRANSPORTS = ("chat_completions", "responses", CLAUDE)
# A `claude setup-token` token can't read the plan's usage, so `stop` and `ask` refuse
# every turn with it. `notify` sends and warns when the plugin sees extra usage. Cap
# spending with the account's own extra-usage setting.
EXTRA_USAGE = ("allow", "notify", "ask", "stop")
DEFAULT_EXTRA_USAGE = "notify"
CONNECTION = {"endpoint", "port", "transport", "api_key_file"}
BEHAVIOR = {"name", "reasoning_effort", "context_window", "extra_usage"}
# The quota share a route draws on. Optional: derived from the credential when
# the catalog leaves it out. See control_plane.routing.config.
QUOTA_GROUP = "quota_group"
EFFORTS = {"none", "minimal", "low", "medium", "high", "xhigh", "max"}
LOCAL = ipaddress.IPv4Address("127.0.0.1")
LAN = tuple(
    ipaddress.IPv4Network(cidr)
    for cidr in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10")
)


def origin(value: object) -> tuple[str, str, int]:
    if not isinstance(value, str) or not re.fullmatch(
        r"https?://[0-9.]+(?::[0-9]{1,5})?/v1/?", value
    ):
        raise ValueError(
            "A model endpoint needs an HTTP(S) IPv4 address ending in /v1."
        )
    url = urlsplit(value)
    try:
        address = ipaddress.IPv4Address(url.hostname or "")
        port = (
            url.port if url.port is not None else (443 if url.scheme == "https" else 80)
        )
    except ValueError:
        raise ValueError("Invalid model endpoint address or port.") from None
    if not port or (address != LOCAL and not any(address in net for net in LAN)):
        raise ValueError("Use a loopback or private network model endpoint.")
    if address == LOCAL and url.scheme != "http":
        raise ValueError("Use HTTP for a Lima host loopback model endpoint.")
    return url.scheme, str(address), port


def address(model: dict[str, Any], *, guest: bool) -> tuple[str, str, int]:
    if "endpoint" in model:
        protocol, host, port = origin(model["endpoint"])
    else:
        protocol, host, port = "http", str(LOCAL), model["port"]
    return protocol, HOST if guest and host == str(LOCAL) else host, port


def connection(value: object, directory: Path) -> dict[str, Any]:
    raw = settings.mapping(value, CONNECTION, "model connection")
    result = raw.copy()
    if "endpoint" in raw:
        protocol, host, port = origin(raw["endpoint"])
        result["endpoint"] = f"{protocol}://{host}:{port}/v1"
    if "port" in raw:
        settings.integer(raw["port"], 1, 65535, "model.port")
    if "endpoint" in raw and "port" in raw:
        raise ValueError("Use one endpoint or port per model connection.")
    if "transport" in raw and raw["transport"] not in TRANSPORTS:
        raise ValueError(
            "model.transport must be chat_completions, responses or claude_subscription"
        )
    if raw.get("api_key_file") is not None:
        result["api_key_file"] = settings.file_ref(
            raw["api_key_file"], directory, "model.api_key_file"
        )
    return result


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


def behavior(raw: dict[str, Any]) -> dict[str, Any]:
    name = raw.get("name")
    if not isinstance(name, str) or not re.fullmatch(
        r"[A-Za-z0-9._:/@+~-]{1,200}", name
    ):
        raise ValueError("model.name must be an endpoint model ID")
    if "reasoning_effort" in raw:
        effort = raw["reasoning_effort"]
        if not isinstance(effort, str) or effort not in EFFORTS:
            raise ValueError("Use a supported Hermes reasoning effort.")
    if "context_window" in raw:
        settings.integer(
            raw["context_window"], 64_000, 2**31 - 1, "model.context_window"
        )
    if "extra_usage" in raw and raw["extra_usage"] not in EXTRA_USAGE:
        raise ValueError("model.extra_usage must be allow, notify, ask or stop")
    return {key: raw[key] for key in sorted(BEHAVIOR) if key in raw}


def resolve_model(
    value: object, directory: Path, connections: dict[str, Any]
) -> dict[str, Any]:
    raw = settings.mapping(
        value, CONNECTION | BEHAVIOR | {"connection", QUOTA_GROUP}, "model"
    )
    alias = raw.get("connection")
    base: dict[str, Any] = {}
    if "connection" in raw:
        if not isinstance(alias, str) or alias not in connections:
            raise ValueError("The model names an unknown host connection.")
        base = {
            key: connections[alias][key]
            for key in CONNECTION
            if key in connections[alias]
        }
    override = connection({key: raw[key] for key in raw.keys() & CONNECTION}, directory)
    if "port" in override and "endpoint" in base:
        scheme, host, _ = origin(base["endpoint"])
        override["endpoint"] = f"{scheme}://{host}:{override.pop('port')}/v1"
    if override.keys() & {"endpoint", "port"}:
        old_origin = (
            address(base, guest=False) if base.keys() & {"endpoint", "port"} else None
        )
        if address(override, guest=False) != old_origin:
            base.pop("api_key_file", None)
        base.pop("endpoint", None)
        base.pop("port", None)
    model = {"transport": "chat_completions"} | base | override | behavior(raw)
    if QUOTA_GROUP in raw:
        model[QUOTA_GROUP] = staffing.slug(raw[QUOTA_GROUP], "model.quota_group")
    if not model.keys() & {"endpoint", "port"}:
        raise ValueError("The model needs an endpoint or port.")
    check_route(model)
    if model.get("api_key_file") is None:
        model.pop("api_key_file", None)
    return model


def quota_group(model: dict[str, Any]) -> str:
    """The quota share a resolved route draws on.

    Two entries that share one key file -- or one Claude login -- share a
    group, so a provider 429 on one cools the other. The catalog overrides the
    derived group when two keys draw on one account.
    """
    declared = model.get(QUOTA_GROUP)
    if isinstance(declared, str):
        return declared
    protocol, host, port = address(model, guest=False)
    key = model.get("api_key_file")
    material = "\n".join(
        (
            str(model.get("transport", "chat_completions")),
            f"{protocol}://{host}:{port}",
            str(Path(key).resolve()) if key else "",
        )
    )
    return "qg-" + hashlib.sha256(material.encode()).hexdigest()[:12]


def entry(catalog: dict[str, Any], alias: str) -> object:
    """A catalog entry without the catalog-only fallback reference."""
    value = catalog[alias]
    if isinstance(value, dict):
        return {key: item for key, item in value.items() if key != "fallback"}
    return value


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


def check_route(model: dict[str, Any]) -> None:
    protocol, host, _ = address(model, guest=False)
    if model["transport"] == CLAUDE:
        # The token travels inside the CONNECT tunnel's TLS to Anthropic, never to the proxy.
        if protocol != "http":
            raise ValueError(
                "A claude_subscription connection names an http:// CONNECT proxy."
            )
    elif "extra_usage" in model:
        raise ValueError("model.extra_usage applies to claude_subscription only.")
    elif model.get("api_key_file") and protocol == "http" and host != str(LOCAL):
        raise ValueError("Use HTTPS for a model key sent across the private network.")


def model_plan(conf: dict[str, Any], directory: Path) -> dict[str, Any]:
    if "models" not in conf:
        if conf.keys() & {"default_model", "agent_models"}:
            raise ValueError("default_model and agent_models require a models mapping.")
        return {"model": settings.model_settings(conf.get("model"), directory)}
    if "model" in conf:
        raise ValueError("Use models or the single model setting.")
    catalog = conf["models"]
    if not isinstance(catalog, dict) or not catalog:
        raise ValueError("models must be a non-empty mapping.")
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
