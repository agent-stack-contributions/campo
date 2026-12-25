"""Parse and render optional per-profile HTTP MCP servers for connected hosts."""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlparse

from control_plane.common.constants import validate_slug

LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
# Single-label DNS hostnames match Docker Compose service aliases on the private
# `campo_host` network (for example, `gdrive-mcp` or `paperclip`), never public domains.
_INTERNAL_SERVICE_HOST = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
_ENV_VAR_REF = re.compile(r"\$\{[A-Za-z_][A-Za-z0-9_]*\}")
_SENSITIVE_HEADER_SUBSTRINGS = ("authorization", "cookie", "token", "secret", "key")
SERVER_KEYS = frozenset({"url", "tools", "headers"})
TOOL_KEYS = frozenset({"include", "exclude", "resources", "prompts"})


@dataclass(frozen=True)
class McpToolsFilter:
    """Optional Hermes tool allowlist, denylist, and resource/prompt flags."""

    include: tuple[str, ...] = ()
    exclude: tuple[str, ...] = ()
    resources: bool | None = None
    prompts: bool | None = None


@dataclass(frozen=True)
class McpServerConfig:
    """Declarative remote or internal HTTP MCP endpoint attached to a Hermes profile."""

    url: str
    tools: McpToolsFilter | None = None
    headers: dict[str, str] = field(default_factory=dict)


def _mapping(value: Any, allowed: frozenset[str], label: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError(f"{label} must be a mapping")
    extra = sorted(set(value) - allowed)
    if extra:
        raise ValueError(f"{label} has unknown keys: {', '.join(extra)}")
    return value


def _validate_url(value: Any, label: str, *, runtime: str = "host") -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label}.url must be a non-empty URL")
    cleaned = value.strip()
    if any(ch in cleaned for ch in ("\n", "\r")) or any(ch.isspace() for ch in cleaned):
        raise ValueError(f"{label}.url must not contain whitespace")
    parsed = urlparse(cleaned)
    if parsed.username is not None or parsed.password is not None:
        raise ValueError(f"{label}.url must not embed credentials")
    hostname = (parsed.hostname or "").lower()
    # Restrict plain HTTP to loopback listeners (and single-label private Docker
    # service names in container mode) so remote MCP calls stay encrypted over HTTPS.
    if parsed.scheme == "https" and hostname:
        return cleaned
    if parsed.scheme == "http" and hostname in LOOPBACK_HOSTS:
        return cleaned
    if (
        parsed.scheme == "http"
        and runtime == "container"
        and _INTERNAL_SERVICE_HOST.fullmatch(hostname)
    ):
        return cleaned
    allowed = (
        "https:// (or http:// on loopback or a single-label internal service name)"
        if runtime == "container"
        else "https:// (or http:// only on a loopback host)"
    )
    raise ValueError(f"{label}.url must use {allowed}")


def _parse_headers(raw: Any, label: str) -> dict[str, str]:
    if raw is None:
        return {}
    if not isinstance(raw, dict) or not raw:
        raise ValueError(f"{label} must be a non-empty mapping")
    headers: dict[str, str] = {}
    for raw_key, raw_value in raw.items():
        if not isinstance(raw_key, str) or not raw_key.strip():
            raise ValueError(f"{label} keys must be non-empty strings")
        key = raw_key.strip()
        if any(ch in key for ch in ("\n", "\r", ":")):
            raise ValueError(f"{label}.{key} is not a valid header name")
        if not isinstance(raw_value, str) or not raw_value.strip():
            raise ValueError(f"{label}.{key} must be a non-empty string")
        value = raw_value.strip()
        if any(ch in value for ch in ("\n", "\r")):
            raise ValueError(f"{label}.{key} must be a single line")
        lower_key = key.lower()
        if any(
            token in lower_key for token in _SENSITIVE_HEADER_SUBSTRINGS
        ) and not _ENV_VAR_REF.search(value):
            raise ValueError(
                f"{label}.{key} must reference an ${{ENV_VAR}} placeholder instead of a literal secret"
            )
        headers[key] = value
    return headers


def _tool_list(raw: Any, label: str) -> tuple[str, ...]:
    if not isinstance(raw, list) or not raw:
        raise ValueError(f"{label} must be a non-empty list of tool names")
    items: list[str] = []
    for index, entry in enumerate(raw):
        if not isinstance(entry, str) or not entry.strip():
            raise ValueError(f"{label}[{index}] must be a non-empty string")
        cleaned = entry.strip()
        if any(ch in cleaned for ch in ("\n", "\r")):
            raise ValueError(f"{label}[{index}] must be a single line")
        items.append(cleaned)
    return tuple(items)


def _parse_tools(raw: Any, label: str) -> McpToolsFilter | None:
    if raw is None:
        return None
    data = _mapping(raw, TOOL_KEYS, label)
    lists = {
        key: _tool_list(data[key], f"{label}.{key}")
        for key in ("include", "exclude")
        if key in data
    }
    # Pinned Hermes (`tools/mcp_tool_registration.py`) lets `include` override
    # `exclude` and silently ignores `exclude` when both are set. Reject both
    # keys together so operators do not assume `exclude` subtracts from `include`;
    # verify Hermes filter semantics against the pinned image before relaxing.
    if len(lists) > 1:
        raise ValueError(f"{label} cannot set both include and exclude")
    flags: dict[str, bool | None] = {}
    for flag in ("resources", "prompts"):
        if flag in data:
            val = data[flag]
            if not isinstance(val, bool):
                raise ValueError(f"{label}.{flag} must be a boolean")
            flags[flag] = val
    return McpToolsFilter(
        include=lists.get("include", ()),
        exclude=lists.get("exclude", ()),
        resources=flags.get("resources"),
        prompts=flags.get("prompts"),
    )


def parse_mcp_servers(
    raw: Any, label: str, *, runtime: str = "host"
) -> dict[str, McpServerConfig]:
    """Validate optional `mcp_servers` mapping on a connected-host Hermes profile."""
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError(f"{label} must be a mapping")
    parsed: dict[str, McpServerConfig] = {}
    for raw_name, entry in raw.items():
        name = validate_slug(raw_name, f"{label} key")
        item_label = f"{label}.{name}"
        data = _mapping(entry, SERVER_KEYS, item_label)
        url = _validate_url(data.get("url"), item_label, runtime=runtime)
        tools = _parse_tools(data.get("tools"), f"{item_label}.tools")
        headers = _parse_headers(data.get("headers"), f"{item_label}.headers")
        parsed[name] = McpServerConfig(url=url, tools=tools, headers=headers)
    return parsed


def render_mcp_servers(servers: Mapping[str, McpServerConfig]) -> dict[str, Any]:
    """Render connected-host MCP servers into Hermes's native `mcp_servers` shape."""
    rendered: dict[str, Any] = {}
    for name, server in servers.items():
        entry: dict[str, Any] = {"url": server.url}
        if server.headers:
            entry["headers"] = dict(server.headers)
        if server.tools is not None:
            tools_cfg: dict[str, Any] = {}
            if server.tools.include:
                tools_cfg["include"] = list(server.tools.include)
            elif server.tools.exclude:
                tools_cfg["exclude"] = list(server.tools.exclude)
            if server.tools.resources is not None:
                tools_cfg["resources"] = server.tools.resources
            if server.tools.prompts is not None:
                tools_cfg["prompts"] = server.tools.prompts
            if tools_cfg:
                entry["tools"] = tools_cfg
        rendered[name] = entry
    return rendered
