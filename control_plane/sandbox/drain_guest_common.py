"""Shared, standard-library-only helpers for the guest drain script.

This module is sent to the guest only as part of the bundle built by
``update_idle.guest_payload``: the host concatenates this file before
``drain_guest.py`` and strips the import of it, so the guest never imports
``control_plane``. Keep it standard-library only and free of a
``__main__`` guard.
"""

import json
import subprocess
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
        body: dict[str, Any] | None = None,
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
    api: Paperclip, company: Any, *, best_effort: bool, held: bool = False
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
        if held and run.get("status") == "queued":
            continue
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
    api: Paperclip, *, best_effort: bool = False, held: bool = False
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
            live.extend(
                _company_live_runs(api, company, best_effort=best_effort, held=held)
            )
        except Exception as error:  # best_effort: skip this company only
            if not best_effort:
                raise
            complete = False
            print(f"Could not list live runs for a company: {error}", flush=True)
    return live, complete


def collect_live_runs(
    api: Paperclip, *, best_effort: bool = False, held: bool = False
) -> list[dict[str, Any]]:
    """Return live runs, printing each one. Stale queued runs are skipped.

    With best_effort, an issue lookup that fails makes the run live rather
    than aborting the whole sweep: a restore must still cancel what it can.
    """
    live, _complete = _collect_live_runs(api, best_effort=best_effort, held=held)
    return live


def _drain_status(api: Paperclip) -> dict[str, Any]:
    try:
        status = api.call("/api/instance/task-drain")
    except TimeoutError:
        raise
    except Exception:  # no confirmed hold: queued runs keep counting
        return {}
    return status if isinstance(status, dict) else {}


def is_saved_hold(status: dict[str, Any]) -> bool:
    """Only explicit boolean confirmations protect queued runs."""
    return status.get("draining") is True and status.get("saved") is True


def held_drain(api: Paperclip) -> dict[str, Any] | None:
    """The drain status while a hold that survives a restart is on."""
    status = _drain_status(api)
    return status if is_saved_hold(status) else None


def has_live_runs(
    api: Paperclip, *, require_status: bool = False, require_hold: bool = False
) -> bool:
    """Whether work is running. Under a confirmed hold queued runs never start.

    ``live-runs`` returns at most 50 rows, newest first, so a long queue can
    hide a running one: the drain's own counters must be zero too.
    """
    status = _drain_status(api)
    if (require_status or require_hold) and (
        not isinstance(status.get("draining"), bool)
        or any(
            type(status.get(key)) is not int for key in ("activeRuns", "pendingWakes")
        )
    ):
        raise DrainError("Could not confirm Paperclip drain status.")
    held = is_saved_hold(status)
    if require_hold and not held:
        raise DrainError("Paperclip lost the saved hold while draining.")
    live = collect_live_runs(api, held=held)
    if status.get("activeRuns") or status.get("pendingWakes"):
        return True
    if status.get("draining") and not held and live:
        if all(run.get("status") == "queued" for run in live):
            raise DrainError(
                "Queued runs cannot start under an unsaved drain. "
                "Please end the drain or cancel the listed runs before retrying."
            )
    return bool(live)
