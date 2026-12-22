#!/usr/bin/env python3
"""Live park and wake probe for one idle, unpinned worker (CAM-521, slice B0).

Run this inside a sandbox guest (for example campo-reference). It records the
worker baseline, stops it, wakes it with the same `up` command `ensure` uses,
and watches the gateway for ten minutes. The script never touches the agent
or the Dashboard and never prints secrets: file contents are reduced to safe
fields, and command output is redacted before it reaches a report.

Stop-only mode supports step 7 (recreate the Paperclip server while the
worker is stopped):  --stop-only --state /tmp/park-wake-step7.json
Then recreate the server, and run the same worker with --wake-only --state.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import time
from collections.abc import Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import cast

# The probe is piped into the guest over standard input and run as `python3 -`
# because the guest has no Campo checkout. Keep it one self-contained file: a
# sibling import would fail there. pylint's 500-line limit is waived for that
# reason; before growing it, check whether a helper can move into
# dashboard_loopback.py or be dropped instead.
# pylint: disable=too-many-lines

# Guest layout written by `campo sandbox`. --home overrides it for a different
# install location; the guest's campo.guest user owns the stack directory.
DEFAULT_HOME = Path("/home/campo.guest/.local/share/campo")
COMPOSE_PROJECT = "campo-sandbox-paperclip"
COMPOSE_FILES = (
    "upstream/docker/docker-compose.yml",
    "compose.yaml",
    "site.compose.yaml",
)
# Design note (CAM-654) park step: `stop --timeout 90`. Docker's default 10 s is
# too short because managed_models.py records a gateway taking about 40 s to
# exit on a loaded guest, so Docker would kill it. If a live B0 run reports
# killed=True, re-check that comment and the guest's stop time before raising
# this: a shorter timeout kills the worker, a much longer one stalls park.
STOP_TIMEOUT_S = 90
# Upper bound for `compose up --wait`. A worker cold start on 6 vCPUs has never
# been measured; an older 3-vCPU worker-plus-Dashboard start took about 95 s.
# 180 s leaves room for that and gateway start while still failing a hung `up`
# during a B0 run. Retune it from B0 start and health timings.
UP_WAIT_TIMEOUT_S = 180
# Design note B0 step 4 says watch for 10 minutes. That also spans the second
# gateway start seen about 190 s after the first (CAM-529), so keep the watch
# well past 190 s before shortening it; otherwise a late restart could pass.
WATCH_SECONDS = 600.0
# One loopback GET every 10 s gives about 60 samples in the watch. A shorter
# poll adds traffic for little value; a longer one could miss a short restart.
POLL_SECONDS = 10.0
# How long to wait for /health after `up --wait` returns. The Compose health
# check only opens the s6 control pipe, not the gateway listener (design note
# correction 3), and a gateway has taken about 40 s to exit or start on a loaded
# guest, so 60 s avoids a false failure while bounding a failed wake. Retune it
# from B0's start and health timings.
HEALTH_WAIT_SECONDS = 60.0
# Added to a Docker or Compose subprocess timeout so the command's own limit
# fires first and its stderr reaches the report; without it Python raises
# TimeoutExpired and the useful Docker message is lost.
OVERHEAD_SECONDS = 30.0
# One GET to loopback /health. A healthy answer takes milliseconds; 5 s covers a
# gateway that is up but busy without holding each poll for long.
HTTP_TIMEOUT_SECONDS = 5.0
# Added to the health GET timeout so `docker exec` startup and teardown fit
# inside the subprocess limit. The script's own socket timeout must fire first:
# if the exec limit expires first, Python raises TimeoutExpired and the report
# loses the connection error. Retune it from B0 health timings before changing.
EXEC_OVERHEAD_SECONDS = 5.0
# Managed slots share Paperclip's network namespace and publish no ports, so a
# guest-side GET to loopback reaches nothing. Ask from inside the slot container
# instead, where the worker's loopback is the shared namespace.
HEALTH_SCRIPT = f"""
import sys, urllib.error, urllib.request
url = sys.argv[1]
opener = urllib.request.build_opener(urllib.request.ProxyHandler({{}}))
try:
    with opener.open(
        urllib.request.Request(url, method="GET"), timeout={HTTP_TIMEOUT_SECONDS}
    ) as response:
        print(response.status)
except urllib.error.HTTPError as exc:
    print(exc.code)
except Exception as exc:
    print(f"{{type(exc).__name__}}: {{exc}}", file=sys.stderr)
    raise SystemExit(1)
""".strip()
REDACTED = "[REDACTED]"
RECOVERY_ACTION = (
    "Confirm /health answers, then resume the paused agent in Paperclip. "
    "If it does not answer, run the same up command again and check the worker log."
)
STOP_FAILED_ACTION = (
    "The stop step failed, so the worker may still be running. Confirm /health "
    "answers, check `docker ps` for the worker, then resume the paused agent."
)
SECRET_MARKERS = (
    "token",
    "secret",
    "password",
    "passwd",
    "authorization",
    "api_key",
    "apikey",
    "cookie",
)
SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?i)\b(bearer)\s+\S+"), r"\1 " + REDACTED),
    (
        re.compile(
            r"(?i)(token|secret|password|passwd|authorization|api[_-]?key|cookie)(\s*[:=]\s*)\S+"
        ),
        r"\1\2" + REDACTED,
    ),
    (re.compile(r"(https?://)[^/\s@]+@"), r"\1" + REDACTED + "@"),
    (re.compile(r"\b(?:gh[pousr]_|sk-|xox[baprs]-)[A-Za-z0-9_-]+"), REDACTED),
)
SAFE_STATE_KEYS = (
    "desired_state",
    "updated_at",
    "gateway_state",
    "exit_reason",
    "session_store",
    "active_agents",
    "parked_profiles",
    "served_profiles",
    "restart_requested",
    "active_work",
    "pid",
    "start_time",
    "listener_base",
    "code_version",
    "code_sha",
)


class ProbeError(RuntimeError):
    """A probe step could not gather its evidence."""


@dataclass(frozen=True)
class Limits:
    stop_timeout: int
    wait_timeout: int
    watch_seconds: float
    poll_seconds: float
    health_wait: float


@dataclass(frozen=True)
class Paths:
    project_dir: Path
    runtimes_file: Path
    meminfo: Path


@dataclass(frozen=True)
class Options:
    docker: str
    paths: Paths
    worker: str
    uid: int
    gateway_port: int
    hermes_home: str
    limits: Limits


@dataclass(frozen=True)
class Baseline:
    recorded_at: str
    container_id: str
    image: str
    image_id: str
    gateway_state: dict[str, object]
    gateway_starts: list[float]
    memory_kib: dict[str, int]


@dataclass(frozen=True)
class StopRecord:
    started_at: str
    finished_at: str
    elapsed_seconds: float
    exit_code: int | None
    oom_killed: bool
    killed: bool
    state_status: str


@dataclass(frozen=True)
class StoppedState:
    baseline: Baseline
    stop: StopRecord


@dataclass(frozen=True)
class WakeRecord:
    command: list[str]
    started_at: str
    finished_at: str
    compose_health_seconds: float
    container_id_after: str
    container_started_at: str | None
    container_start_seconds: float | None


@dataclass(frozen=True)
class HealthResult:
    url: str
    status: int | None
    first_status: int | None
    elapsed_seconds: float
    answered: bool
    error: str | None


@dataclass(frozen=True)
class WatchRecord:
    seconds: float
    polls: int
    health_failures: int
    last_status: int | None
    last_error: str | None


@dataclass(frozen=True)
class RecoveryRecord:
    up_ok: bool
    compose_health_seconds: float | None
    health_status: int | None
    health_answered: bool
    error: str | None = None
    operator_action: str = RECOVERY_ACTION


@dataclass
class Report:  # pylint: disable=too-many-instance-attributes  # one JSON report row
    phase: str
    worker: str
    started_at: str
    baseline: Baseline | None = None
    stop: StopRecord | None = None
    wake: WakeRecord | None = None
    health: HealthResult | None = None
    watch: WatchRecord | None = None
    after: dict[str, object] = field(default_factory=dict)
    memory_after_kib: dict[str, int] | None = None
    gateway_starts_after: list[float] | None = None
    gateway_starts_delta: int | None = None
    profile_mismatches: list[str] = field(default_factory=list)
    checks: dict[str, bool] = field(default_factory=dict)
    pass_probe: bool = False
    error: str | None = None
    recovery: RecoveryRecord | None = None
    next_step: str | None = None
    dashboard_calls: int = 0


def iso_now() -> str:
    return datetime.now(UTC).isoformat()


def redact(text: str) -> str:
    value = text
    for pattern, replacement in SECRET_PATTERNS:
        value = pattern.sub(replacement, value)
    return value


def _clean(value: object) -> object:
    if isinstance(value, dict):
        rows = cast(dict[object, object], value)
        return {
            str(key): REDACTED
            if any(m in str(key).lower() for m in SECRET_MARKERS)
            else _clean(item)
            for key, item in rows.items()
        }
    if isinstance(value, list):
        return [_clean(item) for item in cast(list[object], value)]
    if isinstance(value, str):
        return redact(value)
    if isinstance(value, (bool, int, float)) or value is None:
        return value
    return redact(str(value))


def safe_gateway_state(raw: object) -> dict[str, object]:
    if not isinstance(raw, dict):
        raise ProbeError("gateway_state.json must contain a JSON object")
    rows = cast(dict[str, object], raw)
    return {key: _clean(rows[key]) for key in SAFE_STATE_KEYS if key in rows}


def parse_gateway_starts(text: str) -> list[float]:
    times: list[float] = []
    for line in text.splitlines():
        try:
            times.append(float(line.strip()))
        except ValueError:
            continue
    return times


def _run(
    argv: Sequence[str], timeout: float | None = None, cwd: Path | None = None
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 -- fixed arguments; docker is operator-selected
        list(argv),
        check=False,
        capture_output=True,
        text=True,
        timeout=timeout,
        cwd=cwd,
    )


def _summary(result: subprocess.CompletedProcess[str]) -> str:
    text = "\n".join(part for part in (result.stdout, result.stderr) if part).strip()
    return redact(text[-400:])


def _docker(
    options: Options, *args: str, timeout: float | None = 30.0
) -> subprocess.CompletedProcess[str]:
    try:
        return _run([options.docker, *args], timeout)
    except subprocess.TimeoutExpired as exc:
        raise ProbeError(f"docker {args[0]} timed out") from exc


def _container_row(options: Options, container_id: str) -> dict[str, object]:
    result = _docker(options, "inspect", container_id)
    if result.returncode != 0:
        raise ProbeError(f"docker inspect failed: {_summary(result)}")
    try:
        rows = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise ProbeError("docker inspect did not return JSON") from exc
    if not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict):
        raise ProbeError("docker inspect did not return one container")
    return cast(dict[str, object], rows[0])


def _row_dict(row: dict[str, object], key: str) -> dict[str, object]:
    value = row.get(key)
    return cast(dict[str, object], value) if isinstance(value, dict) else {}


def _find_container(
    options: Options, *, running_only: bool
) -> tuple[str, dict[str, object]]:
    # Each nonblank output line counts as a container ID, so without -q the
    # header turns one match into two. Re-run
    # test_running_container_lookup_ignores_the_docker_ps_header in
    # tests/test_park_wake_probe.py.
    flag = "ps -q" if running_only else "ps -aq"
    args = [
        *flag.split(),
        "--filter",
        f"label=com.docker.compose.project={COMPOSE_PROJECT}",
        "--filter",
        f"label=com.docker.compose.service={options.worker}",
    ]
    result = _docker(options, *args)
    if result.returncode != 0:
        raise ProbeError(f"docker ps failed: {_summary(result)}")
    ids = sorted({line.strip() for line in result.stdout.splitlines() if line.strip()})
    if len(ids) != 1:
        raise ProbeError(
            f"expected one container for {options.worker}, found {len(ids)}"
        )
    return ids[0], _container_row(options, ids[0])


def _container_state(row: dict[str, object]) -> dict[str, object]:
    return _row_dict(row, "State")


def _read_container_file(options: Options, container_id: str, name: str) -> str | None:
    home = options.hermes_home.rstrip("/")
    script = (
        'for dir in "$1"/profiles/paperclip-* "$1"; do '
        'if [ -f "$dir/$2" ]; then cat "$dir/$2"; exit 0; fi; done; exit 44'
    )
    result = _docker(
        options, "exec", container_id, "sh", "-c", script, "sh", home, name
    )
    if result.returncode == 44:
        return None
    if result.returncode != 0:
        raise ProbeError(f"could not read {name}: {_summary(result)}")
    return result.stdout


def _read_state(options: Options, container_id: str) -> dict[str, object]:
    text = _read_container_file(options, container_id, "gateway_state.json")
    if text is None:
        raise ProbeError("gateway_state.json is missing")
    try:
        raw = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ProbeError("gateway_state.json is not valid JSON") from exc
    return safe_gateway_state(raw)


def _read_starts(options: Options, container_id: str) -> list[float]:
    text = _read_container_file(options, container_id, "gateway-starts.log")
    return parse_gateway_starts(text or "")


def _read_memory(options: Options) -> dict[str, int]:
    try:
        lines = options.paths.meminfo.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        raise ProbeError(
            f"could not read {options.paths.meminfo}: {exc.strerror}"
        ) from exc
    memory: dict[str, int] = {}
    for line in lines:
        key, _, rest = line.partition(":")
        if key in ("MemTotal", "MemAvailable", "MemFree") and rest.strip():
            try:
                memory[key] = int(rest.split()[0])
            except (ValueError, IndexError):
                continue
    if "MemTotal" not in memory:
        raise ProbeError("guest memory did not report MemTotal")
    return memory


def record_baseline(
    options: Options, container_id: str, row: dict[str, object]
) -> Baseline:
    state = _container_state(row)
    if state.get("Status") != "running":
        raise ProbeError(
            f"{options.worker} is not running (state {state.get('Status')!r})"
        )
    config = _row_dict(row, "Config")
    return Baseline(
        recorded_at=iso_now(),
        container_id=container_id,
        image=str(config.get("Image", "")),
        image_id=str(row.get("Image", "")),
        gateway_state=_read_state(options, container_id),
        gateway_starts=_read_starts(options, container_id),
        memory_kib=_read_memory(options),
    )


def stop_worker(options: Options, container_id: str) -> StopRecord:
    started_at = iso_now()
    start = time.monotonic()
    result = _docker(
        options,
        "stop",
        "--time",
        str(options.limits.stop_timeout),
        container_id,
        timeout=float(options.limits.stop_timeout) + OVERHEAD_SECONDS,
    )
    elapsed = round(time.monotonic() - start, 3)
    if result.returncode != 0:
        raise ProbeError(f"docker stop failed: {_summary(result)}")
    state = _container_state(_container_row(options, container_id))
    code = state.get("ExitCode")
    exit_code = code if isinstance(code, int) and not isinstance(code, bool) else None
    oom = bool(state.get("OOMKilled"))
    return StopRecord(
        started_at=started_at,
        finished_at=iso_now(),
        elapsed_seconds=elapsed,
        exit_code=exit_code,
        oom_killed=oom,
        killed=exit_code == 137 or oom,
        state_status=str(state.get("Status", "")),
    )


def _up_command(options: Options) -> list[str]:
    command = [
        options.docker,
        "compose",
        "--project-name",
        COMPOSE_PROJECT,
        "--project-directory",
        str(options.paths.project_dir),
    ]
    for name in COMPOSE_FILES:
        command.extend(["-f", name])
    command.extend(
        [
            "up",
            "--wait",
            "--wait-timeout",
            str(options.limits.wait_timeout),
            "--no-deps",
            "--no-build",
            "--pull",
            "never",
            options.worker,
        ]
    )
    return command


def _run_up(options: Options) -> tuple[list[str], str, str, float]:
    command = _up_command(options)
    started_at = iso_now()
    start = time.monotonic()
    try:
        result = _run(
            command,
            timeout=float(options.limits.wait_timeout) + OVERHEAD_SECONDS,
            cwd=options.paths.project_dir,
        )
    except subprocess.TimeoutExpired as exc:
        raise ProbeError("compose up timed out") from exc
    elapsed = round(time.monotonic() - start, 3)
    if result.returncode != 0:
        raise ProbeError(f"compose up failed: {_summary(result)}")
    return command, started_at, iso_now(), elapsed


def _parse_time(value: str) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _health_url(options: Options) -> str:
    return f"http://127.0.0.1:{options.gateway_port}/health"


def _http_status(
    options: Options, container_id: str, url: str
) -> tuple[int | None, str | None]:
    try:
        result = _docker(
            options,
            "exec",
            container_id,
            "/opt/hermes/.venv/bin/python",
            "-c",
            HEALTH_SCRIPT,
            url,
            timeout=HTTP_TIMEOUT_SECONDS + EXEC_OVERHEAD_SECONDS,
        )
    except ProbeError as exc:
        return None, redact(str(exc))
    if result.returncode != 0:
        return None, _summary(result) or f"docker exec exited {result.returncode}"
    lines = result.stdout.strip().splitlines()
    try:
        return int(lines[-1]), None
    except (IndexError, ValueError):
        return None, f"health response was not an HTTP status: {_summary(result)}"


def poll_health(
    options: Options,
    container_id: str,
    wait_seconds: float,
    origin: float | None = None,
) -> HealthResult:
    url = _health_url(options)
    started = origin if origin is not None else time.monotonic()
    first_status: int | None = None
    last_error: str | None = None
    deadline = time.monotonic() + wait_seconds
    while True:
        status, error = _http_status(options, container_id, url)
        if status is not None:
            first_status = status if first_status is None else first_status
            if status == 200:
                return HealthResult(
                    url,
                    status,
                    first_status,
                    round(time.monotonic() - started, 3),
                    True,
                    None,
                )
        else:
            last_error = error
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            # answered means a 200, not merely an HTTP reply: a 500 is recorded
            # in status/first_status but is not a healthy gateway.
            return HealthResult(
                url,
                status,
                first_status,
                round(time.monotonic() - started, 3),
                False,
                last_error,
            )
        time.sleep(min(1.0, remaining))


def wake_worker(options: Options, container_id: str) -> tuple[WakeRecord, HealthResult]:
    start = time.monotonic()
    command, started_at, finished_at, elapsed = _run_up(options)
    try:
        after_id, row = _find_container(options, running_only=True)
    except ProbeError:
        after_id, row = container_id, _container_row(options, container_id)
    state = _container_state(row)
    started_text = str(state.get("StartedAt", "") or "")
    started_dt = _parse_time(started_text)
    started_epoch = _parse_time(started_at)
    start_seconds = None
    if started_dt and started_epoch:
        start_seconds = round(
            max(0.0, started_dt.timestamp() - started_epoch.timestamp()), 3
        )
    health = poll_health(options, after_id, options.limits.health_wait, origin=start)
    wake = WakeRecord(
        command=command,
        started_at=started_at,
        finished_at=finished_at,
        compose_health_seconds=elapsed,
        container_id_after=after_id,
        container_started_at=started_text or None,
        container_start_seconds=start_seconds,
    )
    return wake, health


def watch_worker(options: Options, container_id: str) -> WatchRecord:
    polls = 0
    failures = 0
    last_status: int | None = None
    last_error: str | None = None
    total = max(0.0, options.limits.watch_seconds)
    deadline = time.monotonic() + total
    while total > 0:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(options.limits.poll_seconds, remaining))
        if deadline - time.monotonic() <= 0:
            break
        status, error = _http_status(options, container_id, _health_url(options))
        polls += 1
        last_status, last_error = status, error
        if status != 200:
            failures += 1
            break
    return WatchRecord(round(total, 3), polls, failures, last_status, last_error)


def recover(options: Options, action: str = RECOVERY_ACTION) -> RecoveryRecord:
    try:
        _, _, _, elapsed = _run_up(options)
    except ProbeError as exc:
        return RecoveryRecord(False, None, None, False, redact(str(exc)), action)
    try:
        container_id, _ = _find_container(options, running_only=True)
    except ProbeError as exc:
        return RecoveryRecord(True, elapsed, None, False, redact(str(exc)), action)
    health = poll_health(options, container_id, options.limits.health_wait)
    return RecoveryRecord(
        True, elapsed, health.status, health.answered, health.error, action
    )


def _load_stopped(path: Path) -> StoppedState:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ProbeError(f"could not read state file {path}: {exc}") from exc
    if not isinstance(raw, dict):
        raise ProbeError("state file must contain a JSON object")
    rows = cast(dict[str, object], raw)
    base = rows.get("baseline")
    stop = rows.get("stop")
    if not isinstance(base, dict) or not isinstance(stop, dict):
        raise ProbeError("state file is missing baseline or stop")
    b, s = cast(dict[str, object], base), cast(dict[str, object], stop)
    try:
        state = cast(dict[str, object], b["gateway_state"])
        baseline = Baseline(
            recorded_at=str(b["recorded_at"]),
            container_id=str(b["container_id"]),
            image=str(b["image"]),
            image_id=str(b["image_id"]),
            gateway_state=state,
            gateway_starts=[
                float(str(v)) for v in cast(list[object], b["gateway_starts"])
            ],
            memory_kib={
                str(k): int(str(v))
                for k, v in cast(dict[object, object], b["memory_kib"]).items()
            },
        )
        raw_exit = s.get("exit_code")
        exit_code = (
            raw_exit
            if isinstance(raw_exit, int) and not isinstance(raw_exit, bool)
            else None
        )
        stop_record = StopRecord(
            started_at=str(s["started_at"]),
            finished_at=str(s["finished_at"]),
            elapsed_seconds=float(str(s["elapsed_seconds"])),
            exit_code=exit_code,
            oom_killed=bool(s["oom_killed"]),
            killed=bool(s["killed"]),
            state_status=str(s["state_status"]),
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise ProbeError("state file has malformed fields") from exc
    return StoppedState(baseline, stop_record)


def _write_json(path: Path, value: object) -> None:
    temp = path.with_name(path.name + ".tmp")
    temp.write_text(
        json.dumps(value, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    temp.chmod(0o600)
    temp.replace(path)


def _profile_mismatches(
    before: dict[str, object], after: dict[str, object]
) -> list[str]:
    keys = ("desired_state", "session_store", "served_profiles", "parked_profiles")
    return [key for key in keys if before.get(key) != after.get(key)]


def _finish_checks(report: Report, baseline: Baseline) -> None:
    after_starts = report.gateway_starts_after or []
    delta = (
        len(after_starts) - len(baseline.gateway_starts)
        if report.gateway_starts_after is not None
        else None
    )
    report.gateway_starts_delta = delta
    health = report.health
    watch = report.watch
    report.checks = {
        "stop_recorded": report.stop is not None,
        "not_killed": report.stop is not None and not report.stop.killed,
        "compose_up_ok": report.wake is not None,
        "health_answered": health is not None and health.answered,
        "watch_healthy": watch is not None and watch.health_failures == 0,
        "one_gateway_start": delta == 1,
        "profile_intact": not report.profile_mismatches and bool(report.after),
    }
    report.pass_probe = all(report.checks.values()) and report.error is None
    report.dashboard_calls = 0


def _after_wake(options: Options, report: Report, baseline: Baseline) -> None:
    container_id = (
        report.wake.container_id_after if report.wake else baseline.container_id
    )
    report.after = _read_state(options, container_id)
    report.gateway_starts_after = _read_starts(options, container_id)
    report.memory_after_kib = _read_memory(options)
    report.profile_mismatches = _profile_mismatches(
        baseline.gateway_state, report.after
    )
    report.watch = watch_worker(options, container_id)
    if report.watch.health_failures:
        raise ProbeError(
            f"worker health failed during watch: {report.watch.last_error or report.watch.last_status}"
        )
    _finish_checks(report, baseline)


def execute(
    options: Options, *, stop_only: bool, wake_only: bool, state_path: Path | None
) -> tuple[Report, int]:
    report = Report("run", options.worker, iso_now())
    baseline: Baseline | None = None
    if wake_only:
        if state_path is None:
            raise ProbeError("--wake-only needs --state")
        saved = _load_stopped(state_path)
        baseline, report.stop = saved.baseline, saved.stop
    try:
        if stop_only:
            container_id, row = _find_container(options, running_only=False)
            baseline = record_baseline(options, container_id, row)
            stop = stop_worker(options, container_id)
            report.phase, report.baseline, report.stop = "stopped", baseline, stop
            if state_path is not None:
                _write_json(state_path, asdict(StoppedState(baseline, stop)))
                report.next_step = (
                    f"Recreate the Paperclip server, then run --wake-only --state {state_path} "
                    f"with --worker {options.worker}."
                )
            _finish_checks(report, baseline)
            return (
                report,
                0 if report.stop is not None and not report.stop.killed else 1,
            )
        if baseline is None:
            container_id, row = _find_container(options, running_only=False)
            baseline = record_baseline(options, container_id, row)
            report.phase, report.baseline = "run", baseline
            report.stop = stop_worker(options, container_id)
        else:
            report.phase, report.baseline = "wake_only", baseline
        report.wake, report.health = wake_worker(options, baseline.container_id)
        _after_wake(options, report, baseline)
        if not report.pass_probe:
            report.recovery = recover(options)
        return report, 0 if report.pass_probe else 1
    except ProbeError as exc:
        report.error = redact(str(exc))
        if not stop_only:
            # A failed stop can leave the worker running; say so instead of
            # giving the general wake-failure instruction.
            action = (
                STOP_FAILED_ACTION
                if report.baseline is not None and report.stop is None
                else RECOVERY_ACTION
            )
            report.recovery = recover(options, action)
        return report, 1


def _worker_port(runtimes_file: Path, uid: int) -> int:
    try:
        raw = json.loads(runtimes_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ProbeError(f"could not read runtimes {runtimes_file}: {exc}") from exc
    # The live registry is a top-level list; older policy files wrapped it in
    # "slots". Accept both so a stale file still gives a clear lookup.
    slots = raw.get("slots", []) if isinstance(raw, dict) else raw
    if not isinstance(slots, list):
        raise ProbeError(f"could not read runtimes {runtimes_file}: no slot list")
    for row in cast(list[object], slots):
        if not isinstance(row, dict):
            continue
        item = cast(dict[str, object], row)
        token_file = str(item.get("adminTokenFile", ""))
        name = token_file.rsplit("/", 1)[-1]
        # slot_entry records `dashboard-<uid>`; a Dashboard-only copy may carry
        # the `.dashboard` suffix (team.py creates it with with_suffix), so
        # accept both names.
        if name in (f"dashboard-{uid}", f"dashboard-{uid}.dashboard"):
            port = item.get("port")
            if isinstance(port, int) and not isinstance(port, bool):
                return port
    raise ProbeError(f"worker UID {uid} is not in the runtime registry")


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "--worker", required=True, help="slot service name, for example slot-11001"
    )
    parser.add_argument(
        "--home", type=Path, default=Path(DEFAULT_HOME), help="Campo guest home"
    )
    parser.add_argument(
        "--runtimes-file",
        type=Path,
        default=None,
        help="slot runtime registry (default: <home>/private/team/hermes-runtimes.json)",
    )
    parser.add_argument("--project-dir", type=Path, default=None)
    parser.add_argument("--hermes-home", default="/opt/data")
    parser.add_argument("--meminfo", type=Path, default=Path("/proc/meminfo"))
    parser.add_argument("--gateway-port", type=int, default=None)
    parser.add_argument("--docker", default="docker")
    parser.add_argument("--state", type=Path, default=None)
    parser.add_argument("--stop-only", action="store_true")
    parser.add_argument("--wake-only", action="store_true")
    parser.add_argument(
        "--stop-timeout",
        type=int,
        default=STOP_TIMEOUT_S,
        help="docker stop timeout in seconds (park uses 90; see STOP_TIMEOUT_S)",
    )
    parser.add_argument(
        "--wait-timeout",
        type=int,
        default=UP_WAIT_TIMEOUT_S,
        help="compose up --wait timeout in seconds (see UP_WAIT_TIMEOUT_S)",
    )
    parser.add_argument(
        "--watch-seconds",
        type=float,
        default=WATCH_SECONDS,
        help="how long to watch /health after waking (B0 asks for 600; see WATCH_SECONDS)",
    )
    parser.add_argument(
        "--poll-seconds",
        type=float,
        default=POLL_SECONDS,
        help="seconds between watch polls (see POLL_SECONDS)",
    )
    parser.add_argument(
        "--health-wait",
        type=float,
        default=HEALTH_WAIT_SECONDS,
        help="how long to wait for /health after up returns (see HEALTH_WAIT_SECONDS)",
    )
    parser.add_argument("--write-report", type=Path, default=None)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if args.stop_only and args.wake_only:
        _parser().error("--stop-only and --wake-only cannot be combined")
    try:
        if not args.worker.startswith("slot-") or not args.worker[5:].isdigit():
            raise ProbeError("--worker must look like slot-N")
        uid = int(args.worker[5:])
        runtimes = args.runtimes_file or (
            args.home / "private" / "team" / "hermes-runtimes.json"
        )
        port = (
            args.gateway_port
            if args.gateway_port is not None
            else _worker_port(runtimes, uid)
        )
        options = Options(
            docker=args.docker,
            paths=Paths(
                project_dir=args.project_dir or (args.home / "stack" / "paperclip"),
                runtimes_file=runtimes,
                meminfo=args.meminfo,
            ),
            worker=args.worker,
            uid=uid,
            gateway_port=port,
            hermes_home=args.hermes_home,
            limits=Limits(
                stop_timeout=args.stop_timeout,
                wait_timeout=args.wait_timeout,
                watch_seconds=args.watch_seconds,
                poll_seconds=args.poll_seconds,
                health_wait=args.health_wait,
            ),
        )
        report, code = execute(
            options,
            stop_only=args.stop_only,
            wake_only=args.wake_only,
            state_path=args.state,
        )
        if args.write_report is not None:
            _write_json(args.write_report, asdict(report))
        output = asdict(report)
        output["pass"] = report.pass_probe
        print(json.dumps(output, indent=2, sort_keys=True))
        return code
    except ProbeError as exc:
        print(f"park_wake: {redact(str(exc))}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
