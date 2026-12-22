"""Start Hermes workers and stop idle ones without changing the saved stack."""

import fcntl
import json
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from control_plane.sandbox import (
    approvals,
    capacity,
    dashboard_lease,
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
    return set(json.loads(path.read_text())["parked"]) if path.exists() else set()


def mark(private: Path, uid: int, *, stopped: bool) -> None:
    directory = private / "team"
    with (directory / f"{STATE}.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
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
    deadline = time.monotonic() + install_time.current().service
    while time.monotonic() < deadline:
        for index in range(2):
            with (private / "team" / f"worker-start-{index}").open("a") as lock:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    continue
                yield
                return
        time.sleep(0.2)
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
            timeout=wait + install_time.OVERHEAD,
        )


def ensure_locked(private: Path, state: Path, uid: int) -> None:
    if uid not in {slot[0] for slot in team.slots(private)}:
        raise ValueError("Unknown or retired worker")
    # Leave failed starts marked running so the next apply can repair them.
    mark(private, uid, stopped=False)
    project = state / "paperclip"
    worker = f"slot-{uid}"
    status = subprocess.run(  # noqa: S603 -- fixed query for a registered worker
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
        timeout=install_time.OVERHEAD,
    ).stdout.strip()
    if status.partition(" ")[0] in {"", "exited", "created", "dead"}:
        start(private, state, [worker])
    elif status != "running healthy":
        raise RuntimeError(f"{worker} is not healthy")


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
