"""Probe hosted tools from each ready worker, without giving it any new keys."""

import hashlib
import json
import subprocess
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from control_plane.sandbox import (
    codex_profile,
    doctor_worker,
    hermes_dashboard,
    managed_models,
    staffing,
    tool_delivery,
)
from control_plane.sandbox.doctor_result import Result
from control_plane.sandbox.install import PROFILE
from control_plane.sandbox.services import container, docker
from control_plane.sandbox.tool_preflight import brain_warnings

# Run the HTTP code in the worker's network and under its UID. The only input
# about credentials is a digest of values that this particular UID should have.
WORKER = """
import hashlib
import os
import sys
from pathlib import Path
from urllib.parse import urlsplit
from dotenv import dotenv_values

def tool_env(name):
    return name.startswith(("CAMPO_TOOL_", "CAMPO_WORKLOAD_"))

def check_cli(profile, name, spec):
    path = profile / ROOT / name
    if path.is_symlink() or not checked_version(path, spec):
        raise ProbeError("Codex CLI is missing or differs from the npm pin.")
    if not configured(path, spec):
        raise ProbeError("Codex gateway settings differ from the applied configuration.")

def check_worker(plan):
    if os.getuid() == 0:
        return ["The probe must run as an unprivileged worker."]
    profile = Path(sys.argv[1])
    if not profile.is_dir():
        return ["The worker profile is missing."]
    path = profile / ".env"
    env = dict(os.environ)
    try:
        with path.open() as stream:
            env.update(dotenv_values(stream=stream, interpolate=False))
    except FileNotFoundError:
        pass
    values = {name: value for name, value in env.items() if tool_env(name)}
    actual = {name: hashlib.sha256((value or "").encode()).hexdigest()
              for name, value in values.items()}
    if actual != plan["expected"]:
        return ["Tool or workload variables are missing, stale or not granted."]
    failures = []
    codex_root = profile / ROOT
    expected_cli = {name for name, spec in plan["tools"].items()
                    if "package" in spec and spec["key_var"] in values}
    if codex_root.is_symlink() or (
        codex_root.exists() and {path.name for path in codex_root.iterdir()} != expected_cli
    ):
        failures.append("Unexpected or missing Campo Codex installations.")
    for name, spec in plan["tools"].items():
        granted = spec["key_var"] in values
        if not granted and spec["api"] == "subscription":
            continue
        addr = urlsplit(values[spec["url_var"]] if granted else spec["url"])
        origin = f"{addr.scheme}://{addr.netloc}"
        key = values[spec["key_var"]] if granted else None
        try:
            if spec["api"] == "subscription":
                if "package" not in spec:
                    raise ProbeError("Reapply to install the pinned Codex CLI.")
                check_cli(profile, name, spec)
                subscription(origin)
                continue
            if granted:
                readiness(origin, key, spec["policy"])
            endpoint(origin, spec, key)
        except ProbeError as error:
            failures.append(f"{name}: {error}")
    return failures

try:
    output = check_worker(json.load(sys.stdin))
except (OSError, ValueError, TypeError, KeyError):
    output = ["Could not read the worker profile or tool settings."]
print(json.dumps(output))
"""


def payload(tools: dict[str, Any], identity: dict[str, Any]) -> dict[str, Any]:
    from control_plane.sandbox.project_tools import tool_env

    env = tool_delivery.environment(tools, identity)
    specs = {}
    for name, tool in tools.items():
        url_var, key_var = tool_env(name)
        specs[name] = tool["probe"] | {
            "url": tool["url"],
            "url_var": url_var,
            "key_var": key_var,
        }
    return {
        "expected": {
            name: hashlib.sha256(value.encode()).hexdigest()
            for name, value in env.items()
        },
        "tools": specs,
    }


def worker_source() -> str:
    return (
        Path(__file__).with_name("tool_probe.py").read_text()
        + "\n"
        + Path(codex_profile.__file__).read_text()
        + WORKER
    )


def probe_worker(
    cid: str, uid: str, profile: str, request: dict[str, Any]
) -> list[str]:
    output = docker(
        "exec",
        "-i",
        "--user",
        uid,
        cid,
        "/opt/hermes/.venv/bin/python",
        "-I",
        "-c",
        worker_source(),
        "/opt/data/profiles/" + profile,
        data=json.dumps(request),
    )
    result = json.loads(output)
    if not isinstance(result, list) or not all(
        isinstance(item, str) for item in result
    ):
        raise ValueError("Invalid worker check output.")
    return result


def worker_result(
    directory: Path, agent: dict[str, Any] | None, tools: dict[str, Any]
) -> Result:
    subject = "standing lead" if agent is None else f"worker {agent['id']}"
    try:
        slot = managed_models.slot_for(directory, agent) if agent is not None else None
        worker_id = int(hermes_dashboard.slot_uid(slot)) if slot is not None else None
        with doctor_worker.checking(directory.parent, worker_id) as reason:
            if reason:
                return doctor_worker.unavailable("hosted-tools", subject, reason)
            if agent is None or slot is None:
                cid, uid, profile = (
                    container("hermes", PROFILE),
                    "hermes",
                    PROFILE,
                )
                classification = {"metadata": {staffing.IDENTITY: "lead"}}
            else:
                cid, uid = (
                    hermes_dashboard.slot_container(slot),
                    hermes_dashboard.slot_uid(slot),
                )
                profile = "paperclip-" + agent["id"]
                classification = tool_delivery.classification(directory, agent)
            request = payload(tools, classification)
            failures = probe_worker(cid, uid, profile, request)
    except (OSError, KeyError, RuntimeError, ValueError, subprocess.SubprocessError):
        failures = ["Could not run the tool checks as the worker UID."]
    if failures:
        return Result(
            "hosted-tools",
            subject,
            False,
            "; ".join(failures),
            "Check the worker profile and gateway, then reapply.",
        )
    detail = "granted settings and route checks passed"
    if not request["expected"]:
        http = any(spec["api"] != "subscription" for spec in request["tools"].values())
        detail = (
            "no tool variables; ungranted HTTP routes refused access"
            if http
            else "no tool variables"
        )
    return Result("hosted-tools", subject, True, detail)


def tool_results(
    directory: Path, agents: Sequence[dict[str, Any]], declared: Sequence[str]
) -> list[Result]:
    private = directory.parent
    tools = managed_models.read(private / tool_delivery.PLAN)
    if not tools and not declared:
        return []
    if set(declared) != tools.keys() or any(
        "probe" not in tool for tool in tools.values()
    ):
        return [
            Result(
                "hosted-tools",
                "applied grants",
                False,
                "The grant plan does not match the saved settings.",
                "Apply the sandbox configuration again.",
            )
        ]
    results = [worker_result(directory, None, tools)]
    results.extend(
        worker_result(directory, agent, tools)
        for agent in agents
        if managed_models.is_managed(agent) and agent.get("lifecycleState") == "ready"
    )
    routes = managed_models.read(private / "model-routes.json")
    keys = managed_models.read(private / "model-keys.json")
    for alias in brain_warnings(routes, keys, guest=True):
        results.append(
            Result(
                "hosted-tools",
                f"brain route {alias}",
                True,
                "no LiteLLM key budget verified",
                "Use a virtual key with its own budget.",
                skipped=True,
            )
        )
    return results
