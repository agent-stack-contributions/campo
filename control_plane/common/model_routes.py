"""Pure model-route resolution shared by routing, sandboxes, and connected hosts."""

import hashlib
import ipaddress
import re
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from control_plane.common.constants import validate_slug
from control_plane.common.yaml_io import file_ref, integer, mapping

# Lima exposes the host to guests here. Before changing it, retest model, package repo,
# Forgejo runner and test VM SSH routes, plus TLS IP SAN verification.
HOST = "192.168.5.2"
CLAUDE = "claude_subscription"
TRANSPORTS = ("chat_completions", "responses", CLAUDE)
EXTRA_USAGE = ("allow", "notify", "ask", "stop")
DEFAULT_EXTRA_USAGE = "notify"
CONNECTION = {"endpoint", "port", "transport", "api_key_file"}
BEHAVIOR = {"name", "reasoning_effort", "context_window", "extra_usage"}
QUOTA_GROUP = "quota_group"
EFFORTS = {"none", "minimal", "low", "medium", "high", "xhigh", "max"}
LOCAL = ipaddress.IPv4Address("127.0.0.1")
LAN = tuple(
    ipaddress.IPv4Network(cidr)
    for cidr in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10")
)


def origin(value: object) -> tuple[str, str, int]:
    """Parse and validate a loopback or private-network HTTP(S) `/v1` model endpoint."""
    if not isinstance(value, str) or not re.fullmatch(
        r"https?://[0-9.]+(?::[0-9]{1,5})?/v1/?", value
    ):
        raise ValueError(
            "A model endpoint needs an HTTP(S) IPv4 address ending in /v1."
        )
    url = urlsplit(value)
    try:
        addr = ipaddress.IPv4Address(url.hostname or "")
        port = (
            url.port if url.port is not None else (443 if url.scheme == "https" else 80)
        )
    except ValueError:
        raise ValueError("Invalid model endpoint address or port.") from None
    if not port or (addr != LOCAL and not any(addr in net for net in LAN)):
        raise ValueError("Use a loopback or private network model endpoint.")
    if addr == LOCAL and url.scheme != "http":
        raise ValueError("Use HTTP for a Lima host loopback model endpoint.")
    return url.scheme, str(addr), port


def address(model: dict[str, Any], *, guest: bool) -> tuple[str, str, int]:
    """Return `(scheme, host, port)` for a model entry on host or Lima guest."""
    if "endpoint" in model:
        protocol, host, port = origin(model["endpoint"])
    else:
        protocol, host, port = "http", str(LOCAL), model["port"]
    return protocol, HOST if guest and host == str(LOCAL) else host, port


def connection(value: object, directory: Path) -> dict[str, Any]:
    """Validate and normalize a model connection dict."""
    raw = mapping(value, CONNECTION, "model connection")
    result = raw.copy()
    if "endpoint" in raw:
        protocol, host, port = origin(raw["endpoint"])
        result["endpoint"] = f"{protocol}://{host}:{port}/v1"
    if "port" in raw:
        integer(raw["port"], 1, 65535, "model.port")
    if "endpoint" in raw and "port" in raw:
        raise ValueError("Use one endpoint or port per model connection.")
    if "transport" in raw and raw["transport"] not in TRANSPORTS:
        raise ValueError(
            "model.transport must be chat_completions, responses or claude_subscription"
        )
    if raw.get("api_key_file") is not None:
        result["api_key_file"] = file_ref(
            raw["api_key_file"], directory, "model.api_key_file"
        )
    return result


def behavior(raw: dict[str, Any]) -> dict[str, Any]:
    """Validate model ID, reasoning effort, context window, and extra usage fields."""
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
        integer(raw["context_window"], 64_000, 2**31 - 1, "model.context_window")
    if "extra_usage" in raw and raw["extra_usage"] not in EXTRA_USAGE:
        raise ValueError("model.extra_usage must be allow, notify, ask or stop")
    return {key: raw[key] for key in sorted(BEHAVIOR) if key in raw}


def check_route(model: dict[str, Any]) -> None:
    """Enforce transport/TLS constraints on a resolved model route."""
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


def resolve_model(
    value: object, directory: Path, connections: dict[str, Any]
) -> dict[str, Any]:
    """Resolve one model catalog entry against optional host-local `connections`."""
    raw = mapping(value, CONNECTION | BEHAVIOR | {"connection", QUOTA_GROUP}, "model")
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
        model[QUOTA_GROUP] = validate_slug(raw[QUOTA_GROUP], "model.quota_group")
    if not model.keys() & {"endpoint", "port"}:
        raise ValueError("The model needs an endpoint or port.")
    check_route(model)
    if model.get("api_key_file") is None:
        model.pop("api_key_file", None)
    return model


def quota_group(model: dict[str, Any]) -> str:
    """Return the quota share a resolved route draws on (declared or derived)."""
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
    """Return a catalog entry stripped of its catalog-only `fallback` key."""
    value = catalog[alias]
    if isinstance(value, dict):
        return {key: item for key, item in value.items() if key != "fallback"}
    return value
