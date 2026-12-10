"""Staff the sandbox team from one request the host parsed.

The host parses `./campo sandbox staff` and sends this module a request over
stdin. Every staffing rule stays in `control_plane/sandbox/staffing.py`, and the
hire fields are built by `control_plane/sandbox/organization.py: peer_spec`, the same
shape the seeded peers use. This module only resolves the request into those
calls, waits, and prints what they returned.
"""

import json
import os
import sys
from pathlib import Path
from typing import Any

from control_plane.sandbox import organization, staffing, sync_review
from control_plane.sandbox.install import PRIVATE
from control_plane.sandbox.services import Api, wait

ACTIONS = ("list", "add", "remove")
COLUMNS = (
    "identity",
    "name",
    "role",
    "seniority",
    "model",
    "access",
    "state",
    "forgejo",
)
# The house wait default, so a hire or a termination can take its time.
WAIT_SECONDS = 180


def table(rows: list[dict[str, Any]]) -> str:
    """The roster as the columns the staffing contract lists."""
    cells = [[str(row.get(column) or "-") for column in COLUMNS] for row in rows]
    if not cells:
        return "No staff."
    widths = [
        max(len(COLUMNS[index]), *(len(line[index]) for line in cells))
        for index in range(len(COLUMNS))
    ]
    lines = [list(COLUMNS)]
    lines += cells
    return "\n".join(
        "  ".join(
            value.ljust(widths[index]) for index, value in enumerate(line)
        ).rstrip()
        for line in lines
    )


def listing(api: Api, directory: Path, company: str, request: dict[str, Any]) -> str:
    """`staff list`: read the roster, print it, change nothing."""
    rows = staffing.roster(
        api, company, retired=bool(request.get("all")), directory=directory
    )
    if request.get("json"):
        return json.dumps(rows, indent=2)
    return table(rows)


def hiring(api: Api, directory: Path, company: str, request: dict[str, Any]) -> str:
    """`staff add`: one hire through `staffing.hire`, then wait for `ready`."""
    identity = staffing.slug(request["identity"], "A staffing identity")
    peer: dict[str, Any] = {"id": identity, "name": request["name"]}
    for key in ("role", "access", "seniority", "model", "instructions"):
        if request.get(key) is not None:
            peer[key] = request[key]
    if request.get("can_hire"):
        peer["can_hire"] = True
    agents: list[dict[str, Any]] = api.call(f"/api/companies/{company}/agents")
    existing = next(
        (
            row
            for row in agents
            if staffing.identity_of(row) == identity
            and row.get("lifecycleState") != "terminated"
        ),
        None,
    )
    if request.get("reports_to"):
        # --reports-to is an identity; the hire takes the Paperclip agent id.
        peer["reports_to"] = staffing.live_agent(agents, request["reports_to"])["id"]
    spec = organization.peer_spec(peer)
    agent = staffing.hire(api, company, spec, directory=directory)
    # Skip settle when re-running add on an already-ready agent so we do not rotate
    # its Paperclip key or overwrite its SOUL with only the manager brief.
    if existing is None or existing.get("lifecycleState") != "ready":
        staffing.settle(api, directory, agent, spec)
    actual_role = staffing.role_of(agent) or spec["role"]
    actual_model = (
        staffing.model_of(agent)
        if existing is not None
        else staffing.model_of(agent) or spec.get("model")
    )
    return (
        f"Hired {agent['name']} as {identity} ({agent['id']}), "
        f"role {actual_role}, model {actual_model or '-'}."
    )


def removing(api: Api, directory: Path, company: str, request: dict[str, Any]) -> str:
    """`staff remove`: retire the identity, then wait for `terminated`."""
    identity = staffing.slug(request["identity"], "A staffing identity")
    retirement = staffing.retire(
        api,
        company,
        identity,
        reassign_to=request.get("reassign_to"),
        directory=directory,
    )
    agent = retirement["agent"]
    path = f"/api/agents/{agent['id']}"
    wait(
        f"the retirement of {identity}",
        lambda: api.object(path),
        lambda row: row.get("lifecycleState") == "terminated",
        timeout=WAIT_SECONDS,
    )
    return (
        f"Retired {identity} ({agent['id']}): revoked {retirement['revoked']} "
        "Paperclip key(s)."
    )


def run(directory: Path, request: dict[str, Any]) -> str:
    action = str(request.get("action") or "")
    if action not in ACTIONS:
        raise ValueError(f"Ask for one of {', '.join(ACTIONS)}.")
    session = sync_review.owner(directory)
    if session is None:
        raise RuntimeError("This sandbox has no Paperclip team yet.")
    api, managed = session
    company = str(managed["companyId"])
    if action == "list":
        return listing(api, directory, company, request)
    if action == "add":
        return hiring(api, directory, company, request)
    return removing(api, directory, company, request)


def main() -> None:
    os.umask(0o077)
    try:
        print(run(PRIVATE / "team", json.load(sys.stdin)))
    except (KeyError, ValueError, RuntimeError) as error:
        sys.exit(f"Campo: {error}")


if __name__ == "__main__":
    main()
