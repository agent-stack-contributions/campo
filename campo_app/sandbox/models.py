"""Resolve operator-owned model connections and sandbox model selections."""

import ipaddress
import re
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from campo_app.sandbox import settings

HOST = "192.168.5.2"
KEY_ENV = "CAMPO_MODEL_API_KEY"
ASSIGNED_KEY_ENV = "CAMPO_ASSIGNED_MODEL_API_KEY"
PROVIDER = "campo-gateway"
CONNECTION = {"endpoint", "port", "transport", "api_key_file"}
BEHAVIOR = {"name", "reasoning_effort", "context_window"}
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
    if "transport" in raw and raw["transport"] not in ("chat_completions", "responses"):
        raise ValueError("model.transport must be chat_completions or responses")
    if raw.get("api_key_file") is not None:
        result["api_key_file"] = settings.file_ref(
            raw["api_key_file"], directory, "model.api_key_file"
        )
    return result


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
    return {key: raw[key] for key in sorted(BEHAVIOR) if key in raw}


def resolve_model(
    value: object, directory: Path, connections: dict[str, Any]
) -> dict[str, Any]:
    raw = settings.mapping(value, CONNECTION | BEHAVIOR | {"connection"}, "model")
    alias = raw.get("connection")
    base: dict[str, Any] = {}
    if "connection" in raw:
        if not isinstance(alias, str) or alias not in connections:
            raise ValueError("The model names an unknown host connection.")
        base = connections[alias].copy()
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
    if not model.keys() & {"endpoint", "port"}:
        raise ValueError("The model needs an endpoint or port.")
    protocol, host, _ = address(model, guest=False)
    if model.get("api_key_file") and protocol == "http" and host != str(LOCAL):
        raise ValueError("Use HTTPS for a model key sent across the private network.")
    if model.get("api_key_file") is None:
        model.pop("api_key_file", None)
    return model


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
    allowed = ({"lead"} | peer_ids) - {"default"}
    selections = settings.mapping(
        choices, allowed, "agent_models (use lead or a peer ID)"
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
    configured = (
        settings.host_settings()
        if any(
            isinstance(catalog[alias], dict) and "connection" in catalog[alias]
            for alias in {default, *choices.values()}
        )
        else {}
    )
    selected = {
        alias: resolve_model(
            catalog[alias], directory, configured.get("connections", {})
        )
        for alias in sorted({default, *choices.values()})
    }
    return {
        "model": selected[default],
        "agent_models": {
            role: selected[alias] for role, alias in sorted(choices.items())
        },
    }


def assignments(config: dict[str, Any]) -> dict[str, dict[str, Any]]:
    if not config.get("model"):
        return {}
    return {"default": config["model"], **config.get("agent_models", {})}


def public(model: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in model.items() if key != "api_key_file"}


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
    if model.get("transport") == "responses":
        provider = {"name": PROVIDER, "api": url, "api_mode": "codex_responses"}
        if key_env:
            provider["key_env"] = key_env
        providers[PROVIDER] = provider
        current["provider"] = PROVIDER
    else:
        current.update(provider="custom", base_url=url)
        if key_env:
            current["key_env"] = key_env
    if "context_window" in model:
        current["context_length"] = model["context_window"]
    agent = config.get("agent", {}).copy()
    agent.pop("reasoning_effort", None)
    if "reasoning_effort" in model:
        agent["reasoning_effort"] = model["reasoning_effort"]
    result = config | {"model": current, "agent": agent}
    if providers:
        result["providers"] = providers
    else:
        result.pop("providers", None)
    return result
