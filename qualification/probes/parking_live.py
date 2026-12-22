#!/usr/bin/env python3
"""Live worker parking checks for an operator (CAM-521, slice B5).

Run this inside a sandbox guest where the operator has already turned parking on.
It reads the parking files and asks Docker about workers. It never edits settings
or Paperclip. The `dashboard` and `burst` checks start parked workers through the
sandbox capacity socket. See README.md beside this file for each check, the
command and the parts that stay manual.

Exit codes: 0 pass, 1 check failed, 2 the sandbox is not ready for the check.
"""

from __future__ import annotations

import argparse
import json
import socket
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

# Piped into the guest over standard input, so it must stay one self-contained file.
DEFAULT_HOME = Path("/home/campo.guest/.local/share/campo")
STACK = "campo-sandbox"
# The design's longest wait: 16 workers waking two at a time. A shorter limit
# fails healthy cold starts. Retest with the burst check before changing it.
WAKE_SECONDS = 900
# The sweep runs once a minute and a stop can take 90 s per container. Allow both
# beyond idle_minutes; retune from the times this check reports.
PARK_SLACK_SECONDS = 300
# The design expects about 306 MiB per worker. Guest memory moves with other
# services, so require about two thirds. Retune from reported values.
MIN_FREED_MIB = 200
# The design asks for a burst of 8.
BURST = 8
# Parking and waking take tens of seconds, so 5 s adds little error to the reported
# times without crowding Docker. A longer poll coarsens them; retest `parks`.
POLL_SECONDS = 5.0
# Bounds one read-only Docker command so a hung daemon can't stall a check. Too low
# fails a loaded guest; retest `burst` before lowering it.
COMMAND_SECONDS = 60
# The reply is `ready` or `unavailable`. Cap it so a broken server can't send an
# endless line; a longer reply word needs a larger cap and the capacity tests.
REPLY_BYTES = 32
# Docker errors can be pages long. Keep the end, where the cause usually is; if
# reports lose it, raise this and check the JSON stays readable.
ERROR_CHARS = 300
NOT_READY = 2
# /health is on loopback and answers at once when the gateway listens. 5 s covers
# a busy guest; if `burst` reports healthy workers late, raise it and retest.
HEALTH = (
    "import sys,urllib.request as u;"
    "u.build_opener(u.ProxyHandler({})).open(sys.argv[1],timeout=5)"
)

Run = Callable[[list[str], Path], "subprocess.CompletedProcess[str]"]


class NotReady(RuntimeError):
    """The check cannot start, so it says nothing about parking."""


class Failed(RuntimeError):
    """The sandbox did not behave as the design requires."""


def run_command(argv: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 -- fixed Docker queries for registered workers
        argv,
        cwd=cwd,
        check=False,
        capture_output=True,
        text=True,
        timeout=COMMAND_SECONDS,
    )


@dataclass(frozen=True)
class Worker:
    name: str
    uid: int
    port: int
    admin_port: int


@dataclass(frozen=True)
class Sandbox:
    home: Path
    run: Run = run_command
    pause: Callable[[float], None] = time.sleep
    meminfo: Path = Path("/proc/meminfo")

    @property
    def team(self) -> Path:
        return self.home / "private" / "team"

    @property
    def project(self) -> Path:
        return self.home / "stack" / "paperclip"

    def read(self, name: str, default: Any) -> Any:
        path = self.team / name
        try:
            return json.loads(path.read_text()) if path.is_file() else default
        except (OSError, ValueError) as error:
            raise NotReady(f"Cannot read {path}: {error}") from error

    def workers(self) -> dict[str, Worker]:
        rows = self.read("hermes-profile-policy.json", {}).get("slots", [])
        rows += self.read("hermes-runtimes.json", [])
        retired = {
            int(row["uid"]) for row in self.read("hermes-retired-slots.json", [])
        }
        found = {}
        for row in rows:
            uid = int(Path(row["adminTokenFile"]).name.removeprefix("dashboard-"))
            admin = urlsplit(row["adminUrl"]).port
            if uid not in retired and admin is not None:
                name = f"slot-{uid}"
                found[name] = Worker(name, uid, int(row["port"]), admin)
        if not found:
            raise NotReady(f"No workers are registered under {self.team}")
        return found

    def policy(self) -> dict[str, Any]:
        value = self.read("hermes-parking.json", None)
        if not isinstance(value, dict):
            raise NotReady("Parking has never been set up in this sandbox")
        return value

    def parked(self) -> set[int]:
        return set(self.read("hermes-runtime-state.json", {}).get("parked", []))

    def docker(self, *args: str) -> str:
        result = self.run(["docker", *args], self.project)
        if result.returncode != 0:
            raise Failed(
                f"docker {args[0]} failed: {result.stderr.strip()[-ERROR_CHARS:]}"
            )
        return result.stdout.strip()

    def compose(self, *args: str) -> str:
        files = ("upstream/docker/docker-compose.yml", "compose.yaml")
        return self.docker(
            "compose",
            "--profile",
            "parked",
            "--project-name",
            f"{STACK}-paperclip",
            "--project-directory",
            str(self.project),
            *(part for name in (*files, "site.compose.yaml") for part in ("-f", name)),
            *args,
        )

    def status(self, service: str) -> str:
        return self.compose(
            "ps", "--all", "--format", "{{.State}} {{.Health}}", service
        )

    def stopped(self, worker: Worker) -> bool:
        """Parked means both the record and the container agree."""
        state = self.status(worker.name).partition(" ")[0]
        return worker.uid in self.parked() and state in {"", "exited", "created"}

    def healthy(self, worker: Worker) -> bool:
        """Compose health misses the gateway listener, so ask /health too."""
        if worker.uid in self.parked():
            return False
        if self.status(worker.name) != "running healthy":
            return False
        url = f"http://127.0.0.1:{worker.port}/health"
        command = ("exec", "-T", worker.name, "/opt/hermes/.venv/bin/python")
        try:
            self.compose(*command, "-c", HEALTH, url)
        except Failed:
            return False
        return True

    def stale_image(self, worker: Worker) -> bool:
        config = json.loads(self.compose("config", "--format", "json"))
        image = config["services"][worker.name]["image"]
        wanted = self.docker("image", "inspect", "--format", "{{.Id}}", image)
        container = self.compose("ps", "--all", "--quiet", worker.name)
        return self.docker("inspect", "--format", "{{.Image}}", container) != wanted

    def available_mib(self) -> int:
        for line in self.meminfo.read_text().splitlines():
            if line.startswith("MemAvailable:"):
                return int(line.split()[1]) // 1024
        raise NotReady("Guest memory did not report MemAvailable")

    def wait(self, done: Callable[[], bool], seconds: float, problem: str) -> float:
        start = time.monotonic()
        while not done():
            if time.monotonic() - start >= seconds:
                raise Failed(f"{problem} within {seconds:.0f} s")
            self.pause(POLL_SECONDS)
        return round(time.monotonic() - start, 1)

    @contextmanager
    def capacity(self, request: str) -> Iterator[None]:
        """Send one capacity request. An admin lease lasts while this is open."""
        with socket.socket(socket.AF_UNIX) as connection:
            connection.settimeout(WAKE_SECONDS)
            try:
                connection.connect(str(self.team / "hermes-capacity.sock"))
                connection.sendall(f"{request}\n".encode())
                with connection.makefile("rb") as reply:
                    answer = reply.readline(REPLY_BYTES)
            except OSError as error:
                raise Failed(f"Capacity request {request} failed: {error}") from error
            if answer != b"ready\n":
                raise Failed(f"Capacity request {request} was refused")
            yield


def chosen(sandbox: Sandbox, names: list[str], count: int = 1) -> list[Worker]:
    workers = sandbox.workers()
    if len(set(names)) != count or len(names) != count:
        raise NotReady(f"Pass --worker {count} time(s), each with a different worker")
    unknown = sorted(set(names) - set(workers))
    if unknown:
        raise NotReady(f"Unknown workers: {', '.join(unknown)}")
    return [workers[name] for name in names]


def require_parked(sandbox: Sandbox, workers: list[Worker]) -> None:
    awake = [worker.name for worker in workers if not sandbox.stopped(worker)]
    if awake:
        raise NotReady(f"Park these workers first: {', '.join(awake)}")


def check_parks(sandbox: Sandbox, args: argparse.Namespace) -> dict[str, Any]:
    (worker,) = chosen(sandbox, args.worker)
    policy = sandbox.policy()
    if policy.get("enabled") is not True:
        raise NotReady("Parking is off")
    if worker.port in policy.get("pinned_ports", []):
        raise NotReady(f"{worker.name} is pinned and never parks")
    if not sandbox.healthy(worker):
        raise NotReady(f"{worker.name} must start this check running and healthy")
    before = sandbox.available_mib()
    seconds = args.wait or policy["idle_minutes"] * 60 + PARK_SLACK_SECONDS
    elapsed = sandbox.wait(
        lambda: sandbox.stopped(worker), seconds, f"{worker.name} did not park"
    )
    freed = sandbox.available_mib() - before
    if freed < args.min_freed_mib:
        raise Failed(f"Parked, but available memory rose by only {freed} MiB")
    return {"parked_after_seconds": elapsed, "freed_mib": freed}


def check_parked(sandbox: Sandbox, args: argparse.Namespace) -> dict[str, Any]:
    (worker,) = chosen(sandbox, args.worker)
    if not sandbox.stopped(worker):
        raise Failed(f"{worker.name} is not parked")
    return {}


def check_wakes(sandbox: Sandbox, args: argparse.Namespace) -> dict[str, Any]:
    (worker,) = chosen(sandbox, args.worker)
    require_parked(sandbox, [worker])
    print(f"Now give {worker.name}'s agent work.", file=sys.stderr, flush=True)
    elapsed = sandbox.wait(
        lambda: sandbox.healthy(worker),
        args.wait or WAKE_SECONDS,
        f"{worker.name} did not wake",
    )
    if sandbox.stale_image(worker):
        raise Failed(f"{worker.name} woke on an image the saved stack no longer names")
    return {"healthy_after_seconds": elapsed, "confirm_by_hand": "the run finished"}


def check_dashboard(sandbox: Sandbox, args: argparse.Namespace) -> dict[str, Any]:
    (worker,) = chosen(sandbox, args.worker)
    require_parked(sandbox, [worker])
    with sandbox.capacity(f"admin {worker.admin_port}"):
        if not sandbox.healthy(worker):
            raise Failed(f"{worker.name} is not healthy after a Dashboard request")
        if not sandbox.status(f"{worker.name}-dashboard").startswith("running"):
            raise Failed(f"The {worker.name} Dashboard is not running")
    return {}


def zulip_healthy(sandbox: Sandbox) -> bool:
    found = sandbox.docker(
        "ps",
        "--quiet",
        "--filter",
        f"label=com.docker.compose.project={STACK}-zulip",
        "--filter",
        "label=com.docker.compose.service=zulip",
    )
    if not found:
        return False
    state = sandbox.docker("inspect", "--format", "{{.State.Health.Status}}", found)
    return state == "healthy"


def check_burst(sandbox: Sandbox, args: argparse.Namespace) -> dict[str, Any]:
    workers = chosen(sandbox, args.worker, BURST)
    require_parked(sandbox, workers)
    if not zulip_healthy(sandbox):
        raise NotReady("Zulip must be healthy before the burst")

    def wake(worker: Worker) -> float:
        start = time.monotonic()
        with sandbox.capacity(f"ensure {worker.port}"):
            pass
        sandbox.wait(
            lambda: sandbox.healthy(worker),
            max(0.0, WAKE_SECONDS - (time.monotonic() - start)),
            f"{worker.name} did not answer /health",
        )
        return round(time.monotonic() - start, 1)

    # Send every request even if one fails; map() would cancel the unsent ones.
    with ThreadPoolExecutor(max_workers=BURST) as pool:
        requests = [pool.submit(wake, worker) for worker in workers]
    times = [request.result() for request in requests]
    if max(times) > WAKE_SECONDS:
        raise Failed(f"The slowest worker took {max(times)} s")
    if not zulip_healthy(sandbox):
        raise Failed("Zulip is not healthy after the burst")
    return {"healthy_after_seconds": dict(zip(args.worker, times, strict=True))}


def check_pinned(sandbox: Sandbox, args: argparse.Namespace) -> dict[str, Any]:
    pins = set(sandbox.policy().get("pinned_ports", []))
    workers = [w for w in sandbox.workers().values() if w.port in pins]
    if not workers:
        raise NotReady("No worker is pinned")
    down = [worker.name for worker in workers if not sandbox.healthy(worker)]
    if down:
        raise Failed(f"Pinned workers not running and healthy: {', '.join(down)}")
    return {"pinned": [worker.name for worker in workers]}


def check_awake(sandbox: Sandbox, args: argparse.Namespace) -> dict[str, Any]:
    if sandbox.policy().get("enabled") is not False:
        raise NotReady("Turn parking off and apply before this check")
    workers = list(sandbox.workers().values())
    # A slot with no agent yet runs without a gateway, so don't ask it for /health.
    problems = [w.name for w in workers if sandbox.status(w.name) != "running healthy"]
    if args.dashboards:
        names = [f"{w.name}-dashboard" for w in workers]
        problems += [n for n in names if not sandbox.status(n).startswith("running")]
    if sandbox.parked():
        problems.append("the parked list is not empty")
    if problems:
        raise Failed(f"Not back: {', '.join(problems)}")
    return {"workers": len(workers)}


CHECKS = {
    "parks": check_parks,
    "parked": check_parked,
    "wakes": check_wakes,
    "dashboard": check_dashboard,
    "burst": check_burst,
    "pinned": check_pinned,
    "awake": check_awake,
}


def main(argv: list[str] | None = None, sandbox: Sandbox | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("check", choices=CHECKS)
    parser.add_argument("--worker", action="append", default=[], help="slot-N")
    parser.add_argument("--home", type=Path, default=DEFAULT_HOME)
    parser.add_argument("--wait", type=int, help="override the wait in seconds")
    parser.add_argument("--min-freed-mib", type=int, default=MIN_FREED_MIB)
    parser.add_argument(
        "--dashboards", action="store_true", help="awake: require every Dashboard"
    )
    args = parser.parse_args(argv)
    report: dict[str, Any] = {"check": args.check, "workers": args.worker}
    try:
        report |= CHECKS[args.check](sandbox or Sandbox(args.home), args)
        report["result"], code = "pass", 0
    except NotReady as error:
        report["result"], report["reason"], code = "not run", str(error), NOT_READY
    except (Failed, subprocess.TimeoutExpired) as error:
        report["result"], report["reason"], code = "fail", str(error), 1
    except (AttributeError, IndexError, KeyError, OSError, TypeError, ValueError) as e:
        # A file or Docker answer with an unexpected shape proves nothing.
        reason = f"Unexpected sandbox state: {e!r}"
        report["result"], report["reason"], code = "not run", reason, NOT_READY
    print(json.dumps(report, indent=2))
    return code


if __name__ == "__main__":
    sys.exit(main())
