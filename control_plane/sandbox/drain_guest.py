"""Check live Paperclip runs from inside the VM, including older guests.

The host sends this standard-library-only script over Lima stdin. The owner
password and its session cookie stay inside the VM.
"""

import json
import os
import re
import subprocess
import sys
import time
from http import HTTPStatus
from http.client import HTTPConnection, HTTPException
from http.cookies import SimpleCookie
from pathlib import Path
from typing import Any
from urllib.parse import quote

# Poll slowly enough not to load Paperclip while agents finish writing results.
POLL_SECONDS = 2
# A stuck API call must not consume the whole drain window.
REQUEST_SECONDS = 5
# Bound local Docker discovery separately, so a wedged daemon cannot stall a stop.
DOCKER_SECONDS = 10
# Allow older containers the same shutdown budget as newly deployed Compose stacks.
STOP_GRACE_SECONDS = 120
# A zero wait permits one API sweep so we can refuse rather than guess.
PROBE_SECONDS = 15
# Better Auth rate-limits POST /api/auth/sign-in/email to 3 requests per 10s.
SIGN_IN_MAX_ATTEMPTS = 3
SIGN_IN_DEFAULT_WAIT_SECONDS = 11.0
SIGN_IN_MAX_WAIT_SECONDS = 15.0
PROJECT = "label=com.docker.compose.project=campo-sandbox-paperclip"
# Both halves of a research slot's HAProxy relay carry the slot uid.
RELAY_PATTERN = r"slot-[0-9]+-relay(-server)?"
DOCKER_BIN = Path("/usr/bin/docker")


class DrainError(RuntimeError):
    """The host must not halt the guest if it cannot confirm the drain."""


class RateLimitError(DrainError):
    """Raised when Paperclip returns HTTP 429 with an optional Retry-After delay."""

    def __init__(self, message: str, retry_after: float) -> None:
        super().__init__(message)
        self.retry_after = retry_after


def retry_delay(headers: list[tuple[str, str]]) -> float:
    lowered = {name.lower(): value for name, value in headers}
    for name in ("retry-after", "x-retry-after"):
        raw = lowered.get(name, "").strip()
        if not raw:
            continue
        try:
            seconds = float(raw)
        except ValueError:
            continue
        if seconds >= 0:
            return min(seconds, SIGN_IN_MAX_WAIT_SECONDS)
    return SIGN_IN_DEFAULT_WAIT_SECONDS


def docker(*args: str, timeout: int = DOCKER_SECONDS) -> str:
    return subprocess.check_output(  # noqa: S603 -- fixed Docker commands
        [str(DOCKER_BIN), *args], text=True, timeout=timeout
    ).strip()


def containers(service: str) -> list[str]:
    return docker(
        "ps",
        "--quiet",
        "--filter",
        PROJECT,
        "--filter",
        f"label=com.docker.compose.service={service}",
    ).splitlines()


def paperclip_port(server: str) -> int:
    ports = json.loads(
        docker("inspect", "--format", "{{json .NetworkSettings.Ports}}", server)
    )
    loopback = [
        int(binding["HostPort"])
        for bindings in ports.values()
        for binding in bindings or []
        if binding["HostIp"] == "127.0.0.1"
    ]
    if len(loopback) != 1:
        raise DrainError("Could not find the Paperclip loopback port.")
    return loopback[0]


class Paperclip:
    def __init__(self, port: int, deadline: float) -> None:
        self.port = port
        self.deadline = deadline
        self.cookies = SimpleCookie()

    def call(
        self,
        path: str,
        body: dict[str, str] | None = None,
        *,
        method: str | None = None,
    ) -> Any:
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError
        client = HTTPConnection(
            "127.0.0.1", self.port, timeout=min(remaining, REQUEST_SECONDS)
        )
        headers = {
            "Origin": f"http://127.0.0.1:{self.port}",
            "Content-Type": "application/json",
            "Cookie": "; ".join(
                morsel.OutputString(attrs=[]) for morsel in self.cookies.values()
            ),
        }
        try:
            client.request(
                method or ("GET" if body is None else "POST"),
                path,
                None if body is None else json.dumps(body),
                headers,
            )
            with client.getresponse() as response:
                if not 200 <= response.status < 300:
                    if response.status == HTTPStatus.TOO_MANY_REQUESTS:
                        raise RateLimitError(
                            f"Paperclip returned HTTP {response.status} for {path}.",
                            retry_delay(response.getheaders()),
                        )
                    raise DrainError(
                        f"Paperclip returned HTTP {response.status} for {path}."
                    )
                for name, value in response.getheaders():
                    if name.lower() == "set-cookie":
                        self.cookies.load(value)
                return json.loads(response.read())
        finally:
            client.close()


# Keep _run_issue_id and _stale_queued_run in sync with
# control_plane/sandbox/managed_models.py. This file is sent over Lima stdin and
# cannot import that module; tests/test_sandbox_idle.py checks both copies.
def _run_issue_id(run: dict[str, Any]) -> str | None:
    context = run.get("contextSnapshot")
    context_id = context.get("issueId") if isinstance(context, dict) else None
    for value in (
        run.get("issueId"),
        run.get("nativeIssueId"),
        context_id,
        run.get("taskId"),
        run.get("issueIdentifier"),
    ):
        if isinstance(value, str) and value:
            return value
    return None


def _stale_queued_run(api: Paperclip, run: dict[str, Any]) -> bool:
    """Only a queued run on a terminal issue is safe to ignore."""
    if run.get("status") != "queued":
        return False
    issue_id = _run_issue_id(run)
    if issue_id is None:
        return False
    encoded_issue_id = quote(issue_id, safe="")
    try:
        issue = api.call(f"/api/issues/{encoded_issue_id}")
    except (DrainError, HTTPException, OSError, TimeoutError) as error:
        run_id = run.get("id") or run.get("runId") or "<unknown>"
        raise DrainError(
            "Wait for active Paperclip runs before draining; "
            f"could not verify run {run_id} issue {issue_id}: {error}"
        ) from error
    return isinstance(issue, dict) and issue.get("status") in {"cancelled", "done"}


def _run_label(run: dict[str, Any]) -> dict[str, Any]:
    return {
        "run": run.get("id", run.get("runId")),
        "issue": run.get("issueIdentifier") or run.get("issueId"),
        "agent": run.get("agentName") or run.get("agentId"),
    }


def _company_live_runs(
    api: Paperclip, company: Any, *, best_effort: bool
) -> list[dict[str, Any]]:
    """Live runs for one company; stale queued runs are skipped."""
    if not isinstance(company, dict) or not company.get("id"):
        raise DrainError("Paperclip returned an invalid company.")
    endpoint = f"/api/companies/{quote(company['id'], safe='')}/live-runs"
    runs = api.call(endpoint)
    if not isinstance(runs, list):
        raise DrainError("Paperclip did not return a live-run list.")
    live: list[dict[str, Any]] = []
    for run in runs:
        if not isinstance(run, dict):
            raise DrainError("Paperclip returned an invalid live run.")
        try:
            if _stale_queued_run(api, run):
                continue
        except (DrainError, HTTPException, OSError, TimeoutError):
            if not best_effort:
                raise
        live.append(run)
        print("Live Paperclip run: " + json.dumps(_run_label(run)))
    return live


def _collect_live_runs(
    api: Paperclip, *, best_effort: bool = False
) -> tuple[list[dict[str, Any]], bool]:
    """Collect live runs, returning ``(live, complete)``.

    With best_effort, a failed company list or a failing company is
    reported and skipped: the runs already found are still returned, but
    ``complete`` is False so a caller cannot mistake a partial sweep for
    "no live runs". Without best_effort every failure raises instead.
    """
    try:
        companies = api.call("/api/companies")
    except Exception as error:  # best_effort: report and retry the sweep
        if not best_effort:
            raise
        print(f"Could not list Paperclip companies: {error}", flush=True)
        return [], False
    if not isinstance(companies, list):
        if not best_effort:
            raise DrainError("Paperclip did not return a company list.")
        print("Paperclip did not return a company list.", flush=True)
        return [], False
    live: list[dict[str, Any]] = []
    complete = True
    for company in companies:
        try:
            live.extend(_company_live_runs(api, company, best_effort=best_effort))
        except Exception as error:  # best_effort: skip this company only
            if not best_effort:
                raise
            complete = False
            print(f"Could not list live runs for a company: {error}", flush=True)
    return live, complete


def collect_live_runs(
    api: Paperclip, *, best_effort: bool = False
) -> list[dict[str, Any]]:
    """Return live runs, printing each one. Stale queued runs are skipped.

    With best_effort, an issue lookup that fails makes the run live rather
    than aborting the whole sweep: a restore must still cancel what it can.
    """
    live, _complete = _collect_live_runs(api, best_effort=best_effort)
    return live


def has_live_runs(api: Paperclip) -> bool:
    return bool(collect_live_runs(api))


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
                live, complete = _collect_live_runs(api, best_effort=True)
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
    # `paperclip-password` file. If the seeded owner email or these endpoints
    # change, every planned stop fails closed; re-test with a live Paperclip
    # drain before changing them.
    deadline = time.monotonic() + (timeout or PROBE_SECONDS)
    api = Paperclip(port, deadline)
    login = {
        "email": "owner@example.test",
        "password": password_file.read_text().strip(),
    }
    try:
        _sign_in(api, login, deadline)
        while True:
            active = has_live_runs(api)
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
        servers = containers("server")
        if not servers:
            return  # A fresh VM or upgrade builder has no server to drain.
        if len(servers) != 1:
            raise DrainError("Expected one Paperclip server in the guest.")
        server = servers[0]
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
