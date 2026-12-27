"""Check live Paperclip runs from inside the VM, including older guests.

The host sends this standard-library-only script over Lima stdin, bundled
with drain_guest_common.py by update_idle.guest_payload. The owner
password and its session cookie stay inside the VM.
"""

import json
import os
import re
import subprocess
import sys
import time
from http.client import HTTPException
from pathlib import Path
from typing import Any
from urllib.parse import quote

from control_plane.sandbox.drain_guest_common import (
    DOCKER_BIN,
    DOCKER_SECONDS,
    POLL_SECONDS,
    PROBE_SECONDS,
    PROJECT,
    RELAY_PATTERN,
    REQUEST_SECONDS,
    SIGN_IN_MAX_ATTEMPTS,
    STOP_GRACE_SECONDS,
    _collect_live_runs,
    _run_label,
    containers,
    docker,
    paperclip_port,
)
from control_plane.sandbox.drain_guest_common import (
    SIGN_IN_DEFAULT_WAIT_SECONDS as SIGN_IN_DEFAULT_WAIT_SECONDS,
)
from control_plane.sandbox.drain_guest_common import (
    SIGN_IN_MAX_WAIT_SECONDS as SIGN_IN_MAX_WAIT_SECONDS,
)
from control_plane.sandbox.drain_guest_common import DrainError as DrainError
from control_plane.sandbox.drain_guest_common import Paperclip as Paperclip
from control_plane.sandbox.drain_guest_common import RateLimitError as RateLimitError
from control_plane.sandbox.drain_guest_common import (
    collect_live_runs as collect_live_runs,
)
from control_plane.sandbox.drain_guest_common import has_live_runs as has_live_runs
from control_plane.sandbox.drain_guest_common import held_drain as held_drain
from control_plane.sandbox.drain_guest_common import retry_delay as retry_delay
from control_plane.sandbox.hold_guest import hold, release, seal, supports_hold


def _saved_team_policy(password_file: Path) -> dict[str, Any] | None:
    path = password_file.parent / "team" / "hermes-profile-policy.json"
    if not path.is_file():
        return None
    value = json.loads(path.read_text())
    if not isinstance(value, dict):
        raise DrainError(f"Could not read the saved Paperclip team policy: {path}")
    return value


def _resume_time(agent: dict[str, Any]) -> str | None:
    raw = agent.get("metadata")
    metadata = raw if isinstance(raw, dict) else {}
    for key in ("campoResumesAt", "resumesAt", "resumeAt"):
        value = metadata.get(key) if key == "campoResumesAt" else agent.get(key)
        if value is not None:
            return str(value)
    reason = agent.get("errorReason")
    if isinstance(reason, str):
        try:
            detail = json.loads(reason)
        except ValueError:
            detail = None
        if isinstance(detail, dict) and detail.get("resets_at") is not None:
            return str(detail["resets_at"])
    return None


def _require_active_agent(agent: object, role: str) -> None:
    if not isinstance(agent, dict):
        raise DrainError(f"Could not verify the {role}: Paperclip returned no agent.")
    name = str(agent.get("name") or role)
    reasons: list[str] = []
    lifecycle = agent.get("lifecycleState")
    if lifecycle != "ready":
        detail = agent.get("lifecycleError")
        reasons.append(
            str(detail) if detail else f"lifecycleState is {lifecycle or 'unknown'}"
        )
    if agent.get("status") == "paused":
        raw = agent.get("metadata")
        metadata = raw if isinstance(raw, dict) else {}
        detail = metadata.get("campoPauseReason") or agent.get("pauseReason")
        reasons.append("status is paused" + (f": {detail}" if detail else ""))
    if not reasons:
        return
    message = f"{name} ({role}) is not active for the update: " + "; ".join(reasons)
    resumed = _resume_time(agent)
    if resumed:
        message += f"; known resume time: {resumed}"
    raise DrainError(message)


def _agent_from_agents(
    agents: list[Any], *, identity: str | None = None, agent_id: Any = None
) -> object:
    for agent in agents:
        if not isinstance(agent, dict):
            continue
        if agent_id is not None and agent.get("id") == agent_id:
            return agent
        metadata = agent.get("metadata")
        if identity is not None and isinstance(metadata, dict):
            if metadata.get("campoIdentity") == identity:
                return agent
    return None


def _company_agents(api: Paperclip, company_id: str) -> list[Any]:
    agents = api.call(f"/api/companies/{quote(company_id, safe='')}/agents")
    if not isinstance(agents, list):
        raise DrainError("Could not verify Paperclip agents for this update.")
    return agents


def _require_lead(api: Paperclip, project_id: str, agents: list[Any]) -> None:
    project = api.call(f"/api/projects/{quote(project_id, safe='')}")
    if not isinstance(project, dict) or not isinstance(project.get("leadAgentId"), str):
        raise DrainError("Could not verify the lead for this Paperclip project.")
    lead_id = project["leadAgentId"]
    lead = _agent_from_agents(agents, agent_id=lead_id)
    if lead is None:
        lead = api.call(f"/api/agents/{quote(lead_id, safe='')}")
    _require_active_agent(lead, "lead")


def _require_secretary(api: Paperclip, password_file: Path, agents: list[Any]) -> None:
    if not (password_file.parent / "board-enabled").is_file():
        return
    secretary = _agent_from_agents(agents, identity="board-secretary")
    if secretary is None:
        record = password_file.parent / "team" / "board-secretary.json"
        if record.is_file():
            saved = json.loads(record.read_text())
            agent_id = saved.get("board-secretary") if isinstance(saved, dict) else None
            if isinstance(agent_id, str):
                secretary = api.call(f"/api/agents/{quote(agent_id, safe='')}")
    if secretary is None:
        raise DrainError("Board Secretary is not active: no saved agent was found.")
    _require_active_agent(secretary, "Board Secretary")


def require_active_agents(api: Paperclip, password_file: Path) -> None:
    policy = _saved_team_policy(password_file)
    if policy is None:
        return
    company_id, project_id = policy.get("companyId"), policy.get("projectId")
    if not isinstance(company_id, str) or not isinstance(project_id, str):
        raise DrainError("The saved Paperclip team policy has no company or project.")
    agents = _company_agents(api, company_id)
    _require_lead(api, project_id, agents)
    _require_secretary(api, password_file, agents)


def _sign_in(api: Paperclip, login: dict[str, str], deadline: float) -> None:
    for attempt in range(SIGN_IN_MAX_ATTEMPTS):
        try:
            api.call("/api/auth/sign-in/email", login)
            return
        except RateLimitError as error:
            remaining = deadline - time.monotonic()
            if attempt + 1 >= SIGN_IN_MAX_ATTEMPTS or remaining <= error.retry_after:
                raise
            time.sleep(error.retry_after)


def _cancel_one(api: Paperclip, run: dict[str, Any], cancelled: set[str]) -> None:
    run_id = run.get("id") or run.get("runId")
    if not isinstance(run_id, str) or not run_id or run_id in cancelled:
        return
    print("Cancelling live Paperclip run: " + json.dumps(_run_label(run)), flush=True)
    try:
        api.call(f"/api/heartbeat-runs/{quote(run_id, safe='')}/cancel", method="POST")
    except TimeoutError as error:
        # The request may have reached Paperclip before the client gave up,
        # so do not claim the cancel failed: the next sweep decides whether
        # the run is still live. Not marked cancelled, so it is rechecked.
        print(
            f"Cancel request for Paperclip run {run_id} timed out after "
            f"{REQUEST_SECONDS} seconds; the run may have stopped: {error}",
            flush=True,
        )
    except Exception as error:
        # Not marked cancelled: retry on a later sweep until the deadline.
        print(f"Could not cancel Paperclip run {run_id}: {error}", flush=True)
    else:
        cancelled.add(run_id)


def _cancel_deadline_message(
    *, complete: bool, live: list[dict[str, Any]], cancelled: set[str], wait: int
) -> str:
    if not complete:
        detail = (
            f"Paperclip did not complete a final live-run check after {wait} seconds"
        )
        if cancelled:
            detail += f" (cancelled {len(cancelled)} run(s))"
        return detail + "; restoring anyway."
    return (
        f"Paperclip still has {len(live)} live run(s) after "
        f"{wait} seconds; restoring anyway."
    )


def cancel_live_runs(port: int, password_file: Path, timeout: int = 60) -> None:
    """Best-effort cancel of live runs for a restore; never raises.

    A restore must continue when a run will not stop and when Paperclip
    does not answer at all, so every Paperclip failure here is reported
    and swallowed: the host powers the guest off and applies the snapshot
    regardless.
    """
    wait = max(timeout, 1)
    deadline = time.monotonic() + wait
    try:
        api = Paperclip(port, deadline)
        _sign_in(
            api,
            {
                "email": "owner@example.test",
                "password": password_file.read_text().strip(),
            },
            deadline,
        )
        cancelled: set[str] = set()
        while True:
            try:
                live, complete = _collect_live_runs(
                    api, best_effort=True, held=held_drain(api) is not None
                )
            except Exception as error:
                # A failed sweep is retried like a failed cancel until
                # the deadline, instead of ending the whole attempt.
                live, complete = [], False
                print(f"Could not list live Paperclip runs: {error}", flush=True)
            for run in live:
                _cancel_one(api, run, cancelled)
            if complete and not live:
                return
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                print(
                    _cancel_deadline_message(
                        complete=complete, live=live, cancelled=cancelled, wait=wait
                    ),
                    flush=True,
                )
                return
            time.sleep(min(POLL_SECONDS, remaining))
    except Exception as error:
        # Sign-in (or the password file) failed before any sweep: give up
        # at once, as before. Sweeps inside the loop never reach here.
        print(
            f"Paperclip did not answer for run cancellation ({error}); "
            "restoring without cancelling runs.",
            flush=True,
        )


def drain(
    port: int, password_file: Path, timeout: int, *, check_agents: bool = False
) -> None:
    # This script runs standalone over Lima stdin (including on older guests),
    # so it cannot import `install.EMAIL`. Paperclip exposes `/api/companies`
    # and `/api/companies/<id>/live-runs` only to an authenticated owner
    # session, seeded with `owner@example.test` (`install.EMAIL`) and the
    # `paperclip-password` file. If that email or these endpoints change, every
    # planned stop fails closed; re-test with a live Paperclip drain first.
    deadline = time.monotonic() + (timeout or PROBE_SECONDS)
    api = Paperclip(port, deadline)
    login = {
        "email": "owner@example.test",
        "password": password_file.read_text().strip(),
    }
    try:
        _sign_in(api, login, deadline)
        while True:
            # Where runs can be held, the update waits for them under the hold.
            active = not (check_agents and supports_hold(api)) and has_live_runs(api)
            if check_agents:
                require_active_agents(api, password_file)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError
            if not active:
                return
            if timeout == 0:
                raise TimeoutError
            time.sleep(min(POLL_SECONDS, remaining))
    except TimeoutError:
        raise DrainError(f"Paperclip did not drain within {timeout} seconds.") from None


def resume(marker: Path) -> None:
    if marker.is_file():
        saved = json.loads(marker.read_text())
        # New markers record the explicit start order (db -> server -> gateways
        # -> relays -> dashboards) because gateways join `server`'s network
        # namespace, a relay's slot half joins its slot's, and dashboards join
        # their slot's network namespace. Keep list fallback for markers
        # written before this change.
        groups: list[list[str]] = (
            saved["start"] if isinstance(saved, dict) else list(reversed(saved))
        )
        for group in groups:
            if group:
                # Docker starts the containers in a group one at a time.
                # Give each a share of the budget on cold disks after a restore.
                docker("start", *group, timeout=DOCKER_SECONDS * len(group))
        marker.unlink()


def service_containers(pattern: str) -> list[str]:
    rows = docker(
        "ps",
        "--filter",
        PROJECT,
        "--format",
        '{{.ID}} {{.Label "com.docker.compose.service"}}',
    ).splitlines()
    return [
        container
        for container, service in (row.split(maxsplit=1) for row in rows)
        if re.fullmatch(pattern, service)
    ]


def gateways() -> list[str]:
    return service_containers(r"hermes-dispatch|slot-[0-9]+")


def dashboards() -> list[str]:
    return service_containers(r"slot-[0-9]+-dashboard")


def relays() -> list[str]:
    """Both halves of each research slot's HAProxy relay."""
    return service_containers(RELAY_PATTERN)


def stop_services(marker: Path, server: str) -> None:
    gw = gateways()
    relay = relays()
    dash = dashboards()
    db = containers("db")
    jobs = containers("jobs")
    mlflow = containers("mlflow")
    # Stop server first so Paperclip flushes and stops accepting runs, then the
    # relay halves and dashboards, then the gateways, then the queue, mlflow,
    # and db. Resume cannot simply reverse stop order: gateways share server's
    # network namespace, a relay's server half also shares Paperclip's, its slot
    # half shares the slot gateway's, and dashboards share their slot's
    # namespace, so start must run db -> server -> mlflow/jobs -> gateways ->
    # relays -> dashboards.
    stop_groups = [
        group for group in ([server], dash, relay, gw, jobs, mlflow, db) if group
    ]
    start_groups = [
        group for group in (db, [server], mlflow, jobs, gw, relay, dash) if group
    ]
    pending = marker.with_suffix(".tmp")
    pending.write_text(json.dumps({"start": start_groups}))
    pending.replace(marker)
    try:
        for group in stop_groups:
            docker(
                "stop",
                "--time",
                str(STOP_GRACE_SECONDS),
                *group,
                timeout=STOP_GRACE_SECONDS + DOCKER_SECONDS,
            )
    except (OSError, subprocess.SubprocessError):
        resume(marker)
        raise


def _cancel_action(password_file: Path, timeout: int) -> None:
    """Cancel live runs best-effort; every failure leaves the restore free.

    A leftover stop marker, missing Docker, no running server, or a dead
    Paperclip all leave the host free to power off and apply the snapshot.
    """
    # Deliberately do not resume() a leftover stop marker here: starting
    # containers (10s per container) before the deadline starts would
    # exceed the cancel budget and could start work the snapshot then
    # discards. containers("server") only finds a running server, and
    # the snapshot replaces the disk, including the marker.
    try:
        if not DOCKER_BIN.is_file() or not password_file.is_file():
            return
        servers = containers("server")
        if len(servers) != 1:
            print(
                f"Expected one Paperclip server, found {len(servers)}; "
                "restoring without cancelling runs.",
                flush=True,
            )
            return
        cancel_live_runs(paperclip_port(servers[0]), password_file, timeout)
    except Exception as error:
        print(
            f"Could not cancel live Paperclip runs ({error}); restoring anyway.",
            flush=True,
        )


def _hold_action(action: str, port: int, password_file: Path, timeout: int) -> None:
    deadline = time.monotonic() + (max(timeout, 0) or PROBE_SECONDS)
    api = Paperclip(port, deadline)
    password = password_file.read_text().strip()
    _sign_in(api, {"email": "owner@example.test", "password": password}, deadline)
    if action == "seal":
        seal(api)
    elif action == "release":
        release(api)
    else:
        hold(api, timeout, deadline, lambda: require_active_agents(api, password_file))


def _server(action: str) -> str | None:
    servers = containers("server")
    if len(servers) == 1:
        return servers[0]
    if servers:
        raise DrainError("Expected one Paperclip server in the guest.")
    if action not in ("hold", "seal", "release"):
        return None  # A fresh VM or upgrade builder has no server.
    raise DrainError("No running Paperclip server to hold runs in.")


def _drain_action(action: str, password_file: Path, timeout: int) -> None:
    marker = password_file.with_name("quiesced-containers.json")
    try:
        if action == "resume":
            resume(marker)
            return
        # The idle probe is read-only: do not restore containers from a saved
        # stop marker while checking whether it is safe to update.
        if action != "idle":
            resume(marker)
        if not DOCKER_BIN.is_file() and not password_file.is_file():
            # A fresh VM before Docker and Paperclip setup has no server to drain.
            # If paperclip-password exists without Docker, fall through and fail closed.
            return
        if (server := _server(action)) is None:
            return
        if action in ("hold", "seal", "release"):
            _hold_action(action, paperclip_port(server), password_file, timeout)
            return
        drain(
            paperclip_port(server),
            password_file,
            timeout,
            check_agents=action == "idle",
        )
        if action == "idle":
            return
        stop_services(marker, server)
    except DrainError as error:
        raise SystemExit(str(error)) from None
    except (
        OSError,
        ValueError,
        KeyError,
        TypeError,
        AttributeError,
        HTTPException,
        subprocess.SubprocessError,
    ):
        if action == "resume":
            raise SystemExit(
                "Could not restart the saved Paperclip containers."
            ) from None
        raise SystemExit("Could not verify that Paperclip has no live runs.") from None


def main(action: str, password_file: Path, timeout: int = 0) -> None:
    os.umask(0o077)
    if action == "cancel":
        _cancel_action(password_file, timeout)
        return
    _drain_action(action, password_file, timeout)


if __name__ == "__main__":
    main(sys.argv[1], Path(sys.argv[2]), int(sys.argv[3]) if len(sys.argv) > 3 else 0)
