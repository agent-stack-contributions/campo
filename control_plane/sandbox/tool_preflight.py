"""Check private grant files and gateway limits before touching a sandbox VM."""

import math
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlencode

from control_plane.sandbox import models, project_tools, settings, tool_probe
from control_plane.sandbox.health import endpoint_key
from control_plane.sandbox.tool_probe import ProbeError, object_at


def origin(route: dict[str, Any], *, guest: bool = False) -> str:
    scheme, host, port = models.address(route, guest=guest)
    return f"{scheme}://{host}:{port}"


def ceiling(value: object) -> bool:
    return (
        isinstance(value, (float, int))
        and not isinstance(value, bool)
        and value > 0
        and (not isinstance(value, float) or math.isfinite(value))
    )


def key_info(at: str, key: str) -> dict[str, Any]:
    info = object_at(at + "/key/info", key).get("info")
    if not isinstance(info, dict) or (
        info.get("blocked", False) is not False and info.get("blocked") is not None
    ):
        raise ProbeError("The grant must be an active virtual key.")
    expires = info.get("expires")
    if expires is not None:
        try:
            date = datetime.fromisoformat(expires)
        except (ValueError, TypeError):
            raise ProbeError("The grant has no usable expiration date.") from None
        if (date.replace(tzinfo=UTC) if date.tzinfo is None else date) <= datetime.now(
            UTC
        ):
            raise ProbeError("The grant has expired.")
    return info


def limit(info: dict[str, Any], name: str) -> Any:
    budget = info.get("litellm_budget_table")
    return (
        info.get(name)
        if info.get(name) is not None or not isinstance(budget, dict)
        else budget.get(name)
    )


def grant_limits(at: str, key: str, tool: dict[str, Any]) -> str:
    info = key_info(at, key)
    if tool["api"] == "openai":
        pins = info.get("models")
        if (
            not isinstance(pins, list)
            or not all(isinstance(pin, str) for pin in pins)
            or sorted(pins) != sorted(tool["models"])
        ):
            raise ProbeError("The key's model allowlist differs from the tool's pin.")
    budget = limit(info, "max_budget")
    parallel = limit(info, "max_parallel_requests")
    expect = tool["expect"]
    if not ceiling(budget) or budget > expect["max_budget_usd"]:
        raise ProbeError("Set a positive key budget no higher than the tool limit.")
    if type(parallel) is not int or not 0 < parallel <= expect["max_parallel_requests"]:
        raise ProbeError(
            "Set a positive key concurrency limit no higher than the tool limit."
        )
    team = info.get("team_id")
    if not isinstance(team, str) or not team.strip():
        raise ProbeError("Assign the key to a project team with a budget.")
    query = urlencode({"team_id": team, "key_limit": 1})
    team_info = object_at(at + "/team/info?" + query, key).get("team_info")
    if (
        not isinstance(team_info, dict)
        or team_info.get("team_id") != team
        or not ceiling(team_info.get("max_budget"))
        or team_info.get("blocked") is True
    ):
        raise ProbeError("Set a positive budget on the active project team.")
    return team


def brain_warnings(
    routes: dict[str, Any], keys: dict[str, Any], *, guest: bool = False
) -> list[str]:
    warnings = []
    for alias, route in routes.items():
        key = keys.get(alias)
        actual = route.get("fallback", route)
        if not key or actual.get("transport") == models.CLAUDE:
            continue
        try:
            bounded = ceiling(
                limit(key_info(origin(actual, guest=guest), key), "max_budget")
            )
        except ProbeError:
            bounded = False
        if not bounded:
            warnings.append(alias)
    return warnings


def routes_for(config: dict[str, Any]) -> dict[str, Any]:
    assigned = models.assignments(config)
    return assigned | {
        models.catalog_route_key(alias, assigned): route
        for alias, route in models.catalog(config).items()
    }


def check(config: dict[str, Any]) -> dict[str, Any]:
    """Return the checked delivery payload; do not reopen grant files after this."""
    tools = config.get("project_tools", {})
    if not tools:
        return {}
    connections = settings.host_settings().get("connections", {})
    delivery = project_tools.delivery_request(config, "model", connections=connections)
    teams: dict[str, str] = {}
    for name, tool in tools.items():
        connection = connections[tool["connection"]]
        at = origin(connection)
        grants = delivery["hosted_tools"][name]["grants"]
        for alias, key in grants.items():
            try:
                if tool["kind"] == "cli":
                    tool_probe.request(at + "/", read=False)
                    continue
                tool_probe.readiness(at, key, connection)
                team = grant_limits(at, key, tool)
                if teams.setdefault(at, team) != team:
                    raise ProbeError("Use one project team per workload gateway.")
                tool_probe.endpoint(at, tool, key)
                tool_probe.endpoint(at, tool, None)
            except ProbeError as error:
                raise ProbeError(f"Hosted tool {name}/{alias}: {error}") from None
    brain_routes = routes_for(config)
    keys = {
        alias: endpoint_key(route.get("fallback", route))
        for alias, route in brain_routes.items()
    }
    for alias in brain_warnings(brain_routes, keys):
        print(f"Warning: no LiteLLM key budget verified for brain route {alias}.")
    return delivery
