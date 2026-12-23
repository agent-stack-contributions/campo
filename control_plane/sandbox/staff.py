"""Staff the sandbox team from one request the host parsed.

The host parses `./campo sandbox staff` and sends this module a request over
stdin. Every staffing rule stays in `control_plane/sandbox/staffing.py`, and the
hire fields are built by `control_plane/sandbox/organization.py: peer_spec`, the same
shape the seeded peers use. This module only resolves the request into those
calls, waits, and prints what they returned.
"""

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from control_plane.sandbox import (
    capacity,
    organization,
    staffing,
    sync_review,
    team,
)
from control_plane.sandbox.install import PRIVATE
from control_plane.sandbox.services import Api, wait

ACTIONS = ("list", "add", "remove")
COLUMNS = (
    "identity",
    "name",
    "role",
    "seniority",
    "model",
    "run_timeout_seconds",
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
    for key in ("role", "instructions", "reports_to", *organization.PEER_OPTIONS):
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
    spec = organization.hire_spec(peer, agents)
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


def _rollback_pending(api: Api, private: Path, agent_id: str, uid: int) -> None:
    try:
        current = api.object(f"/api/agents/{agent_id}")
    except Exception:  # preserve pending entry when Paperclip status is unknown
        current = None
    if isinstance(current, dict) and current.get("lifecycleState") not in (
        "terminating",
        "terminated",
    ):
        capacity.unnote_retiring(private, uid)


def slot_in_use(api: Api, company: str, port: int) -> bool:
    """Whether an agent that isn't terminated is bound to this gateway port."""
    return any(
        row.get("lifecycleState") != "terminated"
        and urlparse(str((row.get("adapterConfig") or {}).get("apiBaseUrl") or "")).port
        == port
        for row in api.call(f"/api/companies/{company}/agents")
    )


def removing(api: Api, directory: Path, company: str, request: dict[str, Any]) -> str:
    """`staff remove`: retire the identity, wait for `terminated`, tear down its slot."""
    identity = staffing.slug(request["identity"], "A staffing identity")
    # One locked step covers recording the slot, Paperclip retirement and the
    # teardown, so no other Campo command changes the slots meanwhile. The lock is
    # re-entrant for capacity.retire. It does not stop a hire from claiming a free
    # slot, because Paperclip books slots itself. slot_in_use covers that case.
    with team.deployment_lock(directory.parent):
        agents = api.call(f"/api/companies/{company}/agents")
        live = [
            row
            for row in agents
            if staffing.identity_of(row) == identity
            and row.get("lifecycleState") != "terminated"
        ]
        if len(live) > 1:
            raise RuntimeError("The sandbox peer marker matches more than one agent.")
        retired = staffing.retired_identities(directory)
        already = not live and identity in retired
        uid = capacity.retired_slot(directory.parent, identity)
        if already:
            agent = api.object(f"/api/agents/{retired[identity]}")
            revoked = 0
        else:
            noted: int | None = None
            if live:
                address = (live[0].get("adapterConfig") or {}).get("apiBaseUrl")
                gateway = urlparse(str(address or "")).port
                slot = next(
                    (row for row in team.slots(directory.parent) if row[1] == gateway),
                    None,
                )
                if slot is not None:
                    uid = slot[0]
                    # Paperclip drops the slot's address when it terminates
                    # the agent, so record the UID before that happens.
                    if capacity.note_retiring(
                        directory.parent,
                        slot,
                        identity,
                        profile="paperclip-" + str(live[0]["id"]),
                    ):
                        noted = uid
            try:
                retirement = staffing.retire(
                    api,
                    company,
                    identity,
                    reassign_to=request.get("reassign_to"),
                    directory=directory,
                )
            except BaseException:
                if noted is not None:
                    _rollback_pending(api, directory.parent, str(live[0]["id"]), noted)
                raise
            agent = retirement["agent"]
            revoked = retirement["revoked"]
        wait(
            f"the retirement of {identity}",
            lambda: api.object(f"/api/agents/{agent['id']}"),
            lambda row: row.get("lifecycleState") == "terminated",
            timeout=WAIT_SECONDS,
        )
        answer = (
            f"Retired {identity} ({agent['id']}): revoked {revoked} Paperclip key(s)."
        )
        if uid is None:
            return answer
        state = directory.parent.parent / "stack"
        try:
            capacity.retire(
                directory.parent,
                state,
                uid,
                in_use=lambda port: slot_in_use(api, company, port),
            )
        except (
            OSError,
            RuntimeError,
            ValueError,
            subprocess.SubprocessError,
        ) as error:
            raise RuntimeError(
                f"{answer} Could not remove slot-{uid}: {error}"
            ) from error
    return f"{answer} Removed slot-{uid} containers and compose entries."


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
        # Don't hold the deployment lock here. The hire waits for Paperclip's
        # preparing step, which asks the capacity service for a worker slot, and
        # capacity.grow() takes this lock in its own process. Holding it here
        # made every new hire wait out the capacity timeout and fail. grow()
        # already serializes slot changes.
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
