"""Validate tools and grant references without opening any credential files."""

import math
import re
from pathlib import Path
from typing import Any

from control_plane.sandbox import models, settings, staffing, tool_probe
from control_plane.sandbox.health import endpoint_key

WORKLOAD_ENV = ("CAMPO_WORKLOAD_BASE_URL", "CAMPO_WORKLOAD_API_KEY")
APPLY_MODES = {"install", "upgrade", "model", "vault", "packages"}
COMMON = {"kind", "connection", "expect", "grants"}
MODEL_ID = r"[A-Za-z0-9._:/@+~-]{1,200}"
ROUTE = r"(?:/[A-Za-z0-9._~-]+)*/?"
NUMBER = r"(?:0|[1-9][0-9]*)"
PRERELEASE = rf"(?:{NUMBER}|[0-9]*[A-Za-z-][A-Za-z0-9-]*)"
CODEX_PIN = (
    rf"npm:@openai/codex@{NUMBER}\.{NUMBER}\.{NUMBER}"
    rf"(?:-{PRERELEASE}(?:\.{PRERELEASE})*)?"
    r"(?:\+[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*)?"
)


def tool_env(name: str) -> tuple[str, str]:
    # Slugs cannot contain underscores, so converting dashes cannot collide.
    suffix = staffing.slug(name, "A project tool name").upper().replace("-", "_")
    return f"CAMPO_TOOL_{suffix}_URL", f"CAMPO_TOOL_{suffix}_KEY"


def matches(value: object, pattern: str) -> bool:
    return isinstance(value, str) and re.fullmatch(pattern, value) is not None


def check_models(value: object) -> None:
    if (
        not isinstance(value, list)
        or not value
        or not all(matches(model, MODEL_ID) for model in value)
    ):
        raise ValueError("Project tool models must list pinned model IDs.")
    if len(set(value)) != len(value):
        raise ValueError("Project tool model IDs must be unique.")


def route(value: object, label: str) -> None:
    if (
        not isinstance(value, str)
        or not value.startswith("/")
        or not matches(value, ROUTE)
        or {".", ".."}.intersection(value.split("/"))
    ):
        raise ValueError(f"{label} must be a local route path.")


def limits(value: object, *, paid: bool) -> None:
    keys = {"max_parallel_requests"} | ({"max_budget_usd"} if paid else set())
    expect = settings.mapping(value, keys, "project tool expect")
    parallel = expect.get("max_parallel_requests")
    if type(parallel) is not int or parallel <= 0:
        raise ValueError(
            "Project tool max_parallel_requests must be a positive integer."
        )
    if paid:
        usd = expect.get("max_budget_usd")
        if (
            not isinstance(usd, (int, float))
            or isinstance(usd, bool)
            or usd <= 0
            or (isinstance(usd, float) and not math.isfinite(usd))
        ):
            raise ValueError(
                "Project tool max_budget_usd must be a positive, finite number."
            )


def http_tool(value: dict[str, Any]) -> dict[str, Any]:
    api = value.get("api")
    if api == "openai":
        tool = settings.mapping(
            value, COMMON | {"api", "models"}, "OpenAI project tool"
        )
        check_models(tool.get("models"))
    elif api == "passthrough":
        tool = settings.mapping(
            value, COMMON | {"api", "path", "check"}, "pass-through project tool"
        )
        route(tool.get("path"), "Project tool path")
        check = settings.mapping(
            tool.get("check"), {"method", "path"}, "project tool check"
        )
        if check.get("method") not in ("GET", "HEAD"):
            raise ValueError("Project tool check method must be GET or HEAD.")
        route(check.get("path"), "Project tool check path")
    else:
        raise ValueError("Project HTTP tool api must be openai or passthrough.")
    limits(tool.get("expect"), paid=True)
    return tool


def cli_tool(value: dict[str, Any]) -> dict[str, Any]:
    tool = settings.mapping(
        value,
        COMMON | {"package", "command", "models", "quota_group"},
        "CLI project tool",
    )
    if tool.get("command") != "codex" or not matches(tool.get("package"), CODEX_PIN):
        raise ValueError(
            "A project CLI tool needs the codex command and an exact npm:@openai/codex version."
        )
    check_models(tool.get("models"))
    if "quota_group" in tool:
        staffing.slug(tool["quota_group"], "Project tool quota_group")
    limits(tool.get("expect"), paid=False)
    return tool


def key_path(value: object, directory: Path) -> str:
    # An explicit path prevents a bare pasted token being saved as a file name.
    if (
        not isinstance(value, str)
        or not value.startswith(("/", "./", "../"))
        or value.startswith("//")
        or not value.rsplit("/", 1)[-1].strip()
        or value.rsplit("/", 1)[-1] in (".", "..")
        or any(c in value for c in ("\\", "\x7f"))
    ):
        raise ValueError("A project tool grant must use an explicit key file path.")
    return settings.file_ref(value, directory, "Project tool grant")


def parse(value: object, directory: Path, conf: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError("project_tools must be a mapping.")
    pools = staffing.role_pools(conf)
    identities = settings.identities(conf)
    # The seed can carry old IDs that overlap with a built-in identity.
    built_ins = {"lead", "board-secretary"} if conf.get("board") else {"lead"}
    peers = {peer["id"] for peer in conf.get("organization", {}).get("peers", [])}
    selectors = (identities | pools) - {"default"} - built_ins.intersection(peers)
    result = {}
    for name, item in value.items():
        staffing.slug(name, "A project tool name")
        kind = item.get("kind") if isinstance(item, dict) else None
        if kind == "http":
            tool = http_tool(item)
        elif kind == "cli":
            tool = cli_tool(item)
        else:
            raise ValueError("Project tool kind must be http or cli.")
        staffing.slug(tool.get("connection"), "A project tool connection")
        grants = settings.mapping(
            tool.get("grants"),
            selectors,
            "project tool grants (use declared identities or role pools)",
        )
        if not grants:
            raise ValueError("A project tool needs at least one grant.")
        result[name] = tool | {
            "grants": {
                alias: key_path(path, directory) for alias, path in grants.items()
            }
        }
    return result


def check_connections(tools: dict[str, Any], connections: dict[str, Any]) -> None:
    # Host settings already run models.connection, which uses models.origin to
    # refuse public addresses. Tool grants never use the host model key file.
    for tool in tools.values():
        connection = connections.get(tool["connection"], {})
        if {"port", "endpoint"}.isdisjoint(connection):
            raise ValueError(
                "A project tool needs a host connection with a port or private endpoint."
            )


def check_quota(config: dict[str, Any], connections: dict[str, Any]) -> None:
    routes = list(models.assignments(config).values()) + list(
        models.catalog(config).values()
    )
    routes += [route["fallback"] for route in routes if "fallback" in route]
    for name, tool in config.get("project_tools", {}).items():
        if tool.get("kind") != "cli":
            continue
        connection = connections[tool["connection"]]
        if connection.get("transport", "responses") != "responses":
            raise ValueError(f"Codex tool {name} needs a Responses API connection.")
        if "quota_group" not in tool:
            continue
        address = models.address(connection, guest=True)
        if not any(
            route.get("transport") == "responses"
            and route.get("quota_group") == tool["quota_group"]
            and models.address(route, guest=True) == address
            for route in routes
        ):
            raise ValueError(
                f"Codex tool {name} must share its Responses gateway and quota_group "
                "with a declared brain route, or use a separate login without quota_group."
            )


def grant_alias(
    grants: dict[str, str], agent: dict[str, Any], identities: set[str] | None = None
) -> str | None:
    """Find the saved grant name, not a key value, for a classified agent."""
    identity = staffing.identity_of(agent)
    if identity is None or not staffing.SLUG.fullmatch(identity):
        return None
    if identity in grants and (identities is None or identity in identities):
        return identity
    role = staffing.role_of(agent)
    return (
        role
        if role in grants and (identities is None or role not in identities)
        else None
    )


def delivery_request(
    config: dict[str, Any], mode: str, *, connections: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Resolve host-only references before sending credentials over guest stdin."""
    tools = config.get("project_tools", {})
    if not tools or mode not in APPLY_MODES:
        return {}
    if connections is None:
        connections = settings.host_settings().get("connections", {})
    check_connections(tools, connections)
    check_quota(config, connections)
    identities = settings.identities(config)
    ready = {}
    for name, tool in tools.items():
        connection = connections[tool["connection"]]
        scheme, host, port = models.address(connection, guest=True)
        keys = {}
        # Operators mint keys so Campo holds no gateway admin credential; the
        # trade-off is manual rotation and no Campo-side budget enforcement.
        for alias, path in tool["grants"].items():
            try:
                keys[alias] = endpoint_key({"api_key_file": path})
            except (RuntimeError, ValueError):
                raise RuntimeError(
                    f"Use a private key file with one bearer token for {name}/{alias}."
                ) from None
        ready[name] = {
            "address": [host, port],
            "url": f"{scheme}://{host}:{port}{tool.get('path', '/v1')}",
            "openai": tool.get("api") == "openai",
            "grants": keys,
            "identities": sorted(identities & keys.keys()),
            "probe": {
                "api": tool.get("api", "subscription"),
                **{
                    field: tool[field]
                    for field in ("models", "check", "package", "quota_group")
                    if field in tool
                },
                "policy": {
                    field: connection[field]
                    for field in tool_probe.POLICY
                    if field in connection
                },
            },
        }
    return {"hosted_tools": ready}
