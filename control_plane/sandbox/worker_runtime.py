"""Start Hermes workers and stop them on Paperclip's idle decision.

The single Paperclip server must check queued, running and retry work, then
recheck active ports and mark the port parking without yielding. Dispatch
marks it active and waits for that park before ensure. The slot lock alone
protects Dashboard calls and starts, not the lifetime of a run.
"""

import fcntl
import json
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from control_plane.sandbox import (
    approvals,
    capacity,
    dashboard_lease,
    deployment_lock,
    install_time,
    settings,
    team,
    zone_placement,
)

STATE = "hermes-runtime-state.json"
PARKING = "hermes-parking.json"
# A loaded gateway can take 40 seconds to exit. Recheck on a busy guest
# before shortening this or Docker may kill it before it saves its work.
STOP_SECONDS = 90


def parked(private: Path) -> set[int]:
    path = private / "team" / STATE
    if not path.exists():
        return set()
    data = json.loads(path.read_text())
    entries = data.get("parked") if isinstance(data, dict) else None
    if not isinstance(entries, list) or not all(type(uid) is int for uid in entries):
        raise ValueError("Invalid parked worker list")
    return set(entries)


@contextmanager
def state_lock(private: Path) -> Iterator[None]:
    directory = private / "team"
    with (directory / f"{STATE}.lock").open("a") as lock:
        deployment_lock.acquire(lock.fileno(), fcntl.LOCK_EX)
        yield


def mark(private: Path, uid: int, *, stopped: bool) -> None:
    directory = private / "team"
    with state_lock(private):
        current = parked(private)
        if (uid in current) == stopped:
            return
        if stopped:
            current.add(uid)
        else:
            current.discard(uid)
        settings.atomic_json(directory / STATE, {"parked": sorted(current)})


@contextmanager
def start_limit(private: Path) -> Iterator[None]:
    # Each socket connection runs in its own process. Two starts leave room
    # for Zulip. Check chat latency during a burst before raising this limit.
    # Direct calls allow a full burst of 16 workers in pairs (~760 s).
    # Socket calls also count this wait against the caller's deadline.
    deadline = time.monotonic() + install_time.remaining(install_time.current().service)
    while time.monotonic() < deadline:
        for index in range(2):
            with (private / "team" / f"worker-start-{index}").open("a") as lock:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    continue
                yield
                return
        time.sleep(install_time.remaining(0.2))
    raise TimeoutError("Timed out waiting to start a worker")


def start(private: Path, state: Path, names: list[str]) -> None:
    project = state / "paperclip"
    wait = install_time.current().dashboard
    with start_limit(private):
        subprocess.run(  # noqa: S603 -- registered worker and optional research relays
            [
                *capacity.compose_command(project),
                "up",
                "-d",
                "--wait",
                "--wait-timeout",
                str(wait),
                "--no-deps",
                "--no-build",
                "--pull",
                "never",
                *names,
            ],
            cwd=project,
            check=True,
            stdout=sys.stderr,
            timeout=install_time.remaining(wait + install_time.OVERHEAD),
        )


def worker_status(state: Path, uid: int) -> str:
    project = state / "paperclip"
    worker = f"slot-{uid}"
    return subprocess.run(  # noqa: S603 -- fixed query for a registered worker
        [
            *capacity.compose_command(project),
            "ps",
            "--all",
            "--format",
            "{{.State}} {{.Health}}",
            worker,
        ],
        cwd=project,
        check=True,
        stdout=subprocess.PIPE,
        text=True,
        timeout=install_time.remaining(install_time.OVERHEAD),
    ).stdout.strip()


def ensure_locked(private: Path, state: Path, uid: int, *, admin: bool) -> None:
    if uid not in {slot[0] for slot in team.slots(private)}:
        raise ValueError("Unknown or retired worker")
    # Leave failed starts marked running so the next apply can repair them.
    mark(private, uid, stopped=False)
    status = worker_status(state, uid)
    deadline = time.monotonic() + install_time.current().dashboard
    while status == "running starting" and time.monotonic() < deadline:
        time.sleep(install_time.remaining(1))
        status = worker_status(state, uid)
    if status.partition(" ")[0] in {"", "exited", "created", "dead"}:
        # Only a full deploy can restore both halves of a research relay.
        if zone_placement.zones(private / "team").get(uid) == team.ZONE_RESEARCH:
            raise RuntimeError("Redeploy the research worker and its relay together")
        # A surviving Dashboard may still use the old worker's network.
        # Remove it first so even a retry after a failed up gets a fresh one.
        dashboard_lease.compose(state, uid, "rm", "-f", "-s")
        start(private, state, [f"slot-{uid}"])
    elif not admin and status != "running healthy":
        # Repair and retirement still need admin access to unhealthy workers.
        raise RuntimeError(f"slot-{uid} is not healthy")


def can_park(private: Path, uid: int, port: int) -> bool:
    directory = private / "team"
    path = directory / PARKING
    if not path.is_file() or approvals.mode(private) != "off":
        return False
    policy = json.loads(path.read_text())
    pins = policy.get("pinned_ports") if isinstance(policy, dict) else None
    return (
        isinstance(pins, list)
        and all(type(pin) is int for pin in pins)
        and policy.get("enabled") is True
        and port not in pins
        and zone_placement.zones(directory).get(uid, team.ZONE_PRIVATE)
        == team.ZONE_PRIVATE
        and uid not in capacity.retired_uids(private)
        and any(slot[:2] == (uid, port) for slot in team.slots(private))
    )


def request(private: Path, state: Path, verb: str, port: int) -> None:
    uid = next(
        (uid for uid, gateway, _ in team.slots(private) if gateway == port), None
    )
    if uid is None:
        raise ValueError("Unknown gateway port")
    if verb == "ensure":
        with dashboard_lease.held(private, state, uid, dashboard=False):
            return
    with dashboard_lease.exclusive(dashboard_lease.directory(private, uid), 0):
        if verb != "park" or not can_park(private, uid, port):
            raise RuntimeError("Worker cannot be parked")
        parked(private)  # Reject corrupt state before stopping anything.
        project = state / "paperclip"
        for name in (f"slot-{uid}-dashboard", f"slot-{uid}"):
            subprocess.run(  # noqa: S603 -- stop only this registered slot
                [
                    *capacity.compose_command(project),
                    "stop",
                    "--timeout",
                    str(STOP_SECONDS),
                    name,
                ],
                cwd=project,
                check=True,
                stdout=sys.stderr,
                timeout=STOP_SECONDS + install_time.OVERHEAD,
            )
        mark(private, uid, stopped=True)


@contextmanager
def worker_running(directory: Path, agent: dict[str, Any]) -> Iterator[None]:
    """Keep one managed worker awake across all calls in a settings change.

    Once parking has been configured, require a healthy worker even when
    parking is off. A previous wake may have failed. Use Dashboard admin
    access for repairs; normal settings changes require a successful ensure.
    """
    from control_plane.sandbox import hermes_dashboard, install, managed_models

    if not (directory / PARKING).exists() and not (directory / STATE).exists():
        yield  # Older installs cannot park a worker.
        return
    uid = int(hermes_dashboard.slot_uid(managed_models.slot_for(directory, agent)))
    with dashboard_lease.held(directory.parent, install.STATE, uid, dashboard=False):
        yield
