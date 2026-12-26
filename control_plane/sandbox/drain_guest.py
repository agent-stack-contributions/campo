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

    def call(self, path: str, body: dict[str, str] | None = None) -> Any:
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
                "GET" if body is None else "POST",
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
    except DrainError as error:
        run_id = run.get("id") or run.get("runId") or "<unknown>"
        raise DrainError(
            "Wait for active Paperclip runs before draining; "
            f"could not verify run {run_id} issue {issue_id}: {error}"
        ) from error
    return isinstance(issue, dict) and issue.get("status") in {"cancelled", "done"}


def has_live_runs(api: Paperclip) -> bool:
    companies = api.call("/api/companies")
    if not isinstance(companies, list):
        raise DrainError("Paperclip did not return a company list.")
    active = False
    for company in companies:
        endpoint = f"/api/companies/{quote(company['id'], safe='')}/live-runs"
        runs = api.call(endpoint)
        if not isinstance(runs, list):
            raise DrainError("Paperclip did not return a live-run list.")
        active_runs = []
        for run in runs:
            if not isinstance(run, dict):
                raise DrainError("Paperclip returned an invalid live run.")
            if _stale_queued_run(api, run):
                continue
            active_runs.append(run)
            label = {
                "run": run.get("id", run.get("runId")),
                "issue": run.get("issueIdentifier") or run.get("issueId"),
                "agent": run.get("agentName") or run.get("agentId"),
            }
            print("Active Paperclip run: " + json.dumps(label))
        active = active or bool(active_runs)
    return active


def drain(port: int, password_file: Path, timeout: int) -> None:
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
        for attempt in range(SIGN_IN_MAX_ATTEMPTS):
            try:
                api.call("/api/auth/sign-in/email", login)
                break
            except RateLimitError as error:
                remaining = deadline - time.monotonic()
                if (
                    attempt + 1 >= SIGN_IN_MAX_ATTEMPTS
                    or remaining <= error.retry_after
                ):
                    raise
                time.sleep(error.retry_after)
        while True:
            active = has_live_runs(api)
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


def main(action: str, password_file: Path, timeout: int = 0) -> None:
    os.umask(0o077)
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
        drain(paperclip_port(server), password_file, timeout)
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


if __name__ == "__main__":
    main(sys.argv[1], Path(sys.argv[2]), int(sys.argv[3]) if len(sys.argv) > 3 else 0)
