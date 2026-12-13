"""A recording stand-in for `docker exec ... node` of the Hermes Dashboard helper."""

import json
from typing import Any
from unittest.mock import Mock

from control_plane.sandbox import hermes_dashboard


def fake_docker() -> Mock:
    """Answer each Dashboard batch with one empty result per call."""

    def run(
        *_args: str, data: str | None = None, reason: bool = False, **_options: int
    ) -> str:
        if data is None:
            return ""
        return json.dumps([None] * len(json.loads(data)["calls"]))

    return Mock(side_effect=run)


def install(monkeypatch: Any, *modules: Any) -> Mock:
    """Route the helper's and the given modules' docker calls to one recorder."""
    docker = fake_docker()
    for module in (hermes_dashboard, *modules):
        monkeypatch.setattr(module, "docker", docker)
    monkeypatch.setattr(hermes_dashboard, "container", lambda *_: "fixture")
    return docker


def requests(docker: Mock) -> list[dict[str, Any]]:
    """Every Dashboard request sent on stdin, in order."""
    return [
        json.loads(call.kwargs["data"])
        for call in docker.call_args_list
        if "data" in call.kwargs
    ]


def writes(docker: Mock) -> list[dict[str, Any]]:
    """The profile writes: {profile, env: {name: value or None}, config}."""
    found = []
    for request in requests(docker):
        if request["op"] != "calls":
            continue
        view: dict[str, Any] = {"profile": request["profile"], "env": {}}
        for item in request["calls"]:
            body = item["body"]
            if item["path"] == "/api/env":
                view["env"][body["key"]] = body.get("value")
            elif item["path"].startswith("/api/config"):
                view["config"] = body["config"]
        found.append(view)
    return found
