"""Find the real profile and run the workload without passing it a key."""

from __future__ import annotations

import json
import sys
from typing import Any

from control_plane.sandbox import (
    hermes_dashboard,
    managed_models,
    staffing,
    sync_review,
)
from control_plane.sandbox.install import PRIVATE
from control_plane.sandbox.services import docker

TEAM = PRIVATE / "team"


def worker(identity: str) -> tuple[str, str, str]:
    """The container, the user id and the profile directory of one worker."""
    session = sync_review.owner(TEAM)
    if session is None:
        raise RuntimeError("The qualification team is missing.")
    api, policy = session
    agent = staffing.live_agent(
        api.call(f"/api/companies/{policy['companyId']}/agents"), identity
    )
    if agent.get("lifecycleState") != "ready":
        raise RuntimeError("The qualification worker is not ready.")
    slot = managed_models.slot_for(TEAM, agent)
    return (
        hermes_dashboard.slot_container(slot),
        hermes_dashboard.slot_uid(slot),
        "paperclip-" + agent["id"],
    )


def run(request: dict[str, Any]) -> str:
    """Run one worker operation under the worker's own user id."""
    # Docker exec starts outside the gateway turn. The relay probe reads
    # comments rather than borrowing a run ID from the host.
    cid, uid, profile = worker(request["identity"])
    return docker(
        "exec",
        "-i",
        "--user",
        uid,
        cid,
        "/opt/hermes/.venv/bin/python",
        "-I",
        "-c",
        request["source"],
        "/opt/data/profiles/" + profile,
        data=json.dumps(request["task"]),
    )


if __name__ == "__main__":
    try:
        print(run(json.load(sys.stdin)).strip())
    except Exception:
        sys.exit("Could not run the qualification under the worker's UID.")
