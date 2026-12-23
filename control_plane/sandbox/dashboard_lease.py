"""Start slot Dashboards for admin calls and drain them before upgrades."""

import fcntl
import getpass
import json
import os
import secrets
import socket
import subprocess
import sys
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Any

from control_plane.sandbox import (
    approvals,
    capacity,
    deployment_lock,
    install_time,
    settings,
    team,
)


class Busy(RuntimeError):
    """The Dashboard still has a user."""


# Observed cold start on a busy 3-vCPU guest. Starts run in pairs.
# Too low eats into apply time; too high rejects feasible wakes. Remeasure
# cold pairs under load and rerun test_wake_budget before changing this.
COLD_SECONDS = 95


def directory(private: Path, uid: int) -> Path:
    path = private / "team" / f"dashboard-{uid}"
    path.mkdir(mode=0o700, exist_ok=True)
    return path


@contextmanager
def exclusive(path: Path, deadline: float) -> Iterator[None]:
    # Never wait on a reader while holding start: it may need start itself.
    while True:
        with (path / "start").open("a") as start, (path / "lease").open("a") as lease:
            try:
                for handle in (start, lease):
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                pass
            else:
                yield
                return
        if time.monotonic() >= deadline:
            raise Busy(f"{path.name} is busy. Retry after profile changes finish.")
        time.sleep(install_time.remaining(0.2))


def compose(state: Path, uid: int, *args: str) -> None:
    project = state / "paperclip"
    subprocess.run(  # noqa: S603 -- only registered slots and fixed Compose arguments
        [*capacity.compose_command(project), *args, f"slot-{uid}-dashboard"],
        cwd=project,
        check=True,
        stdout=sys.stderr,
        # Allow the same slow Docker response as a cold start, plus command overhead.
        # TimeoutExpired aborts the upgrade before deploy. During first rotation
        # the marker stays unwritten, so a retry rotates earlier slots again.
        # Before changing this, test removal on a busy host and retry after
        # a timeout partway through a multi-slot upgrade.
        timeout=install_time.remaining(
            install_time.current().dashboard + install_time.OVERHEAD
        ),
    )


def rotate(key: Path) -> None:
    value = secrets.token_hex(32) + "\n"
    settings.atomic_text(key, value)
    # The slot user can read only the copy mounted in its own Dashboard.
    settings.atomic_text(key.with_suffix(".dashboard"), value, mode=0o444)


@contextmanager
def locked_slots(private: Path) -> Iterator[list[int]]:
    with team.deployment_lock(private), ExitStack() as stack:
        uids = sorted({uid for uid, _, _ in team.slots(private)})
        deadline = time.monotonic() + install_time.current().capacity
        for uid in uids:
            stack.enter_context(exclusive(directory(private, uid), deadline))
        yield uids


@contextmanager
def maintenance(
    private: Path, state: Path, *, upgrade: bool = True
) -> Iterator[list[str]]:
    """Drain admin calls before Compose can replace a worker network namespace."""
    marker = private / "team/dashboard-tokens-rotated"
    # apply_sandbox already holds this re-entrant lock during upgrades.
    with locked_slots(private) as uids:
        # Compose reads the deployed file, not the private overlay prepared
        # for the next deploy. New registry slots may not exist there yet.
        site = state / "paperclip/site.compose.yaml"
        dashboards = capacity.defined_services(
            site.read_text() if site.is_file() else "",
            [f"slot-{uid}-dashboard" for uid in uids],
        )
        for uid in uids:
            key = private / "team/secrets" / f"dashboard-{uid}"
            copy = key.with_suffix(".dashboard")
            deployed = f"slot-{uid}-dashboard" in dashboards
            # Remove the stateless Dashboard container so recreating the worker
            # never leaves it attached to a deleted network namespace, and so
            # token rotation always mounts the replacement files.
            if deployed:
                compose(state, uid, "rm", "-f", "-s")
            if not upgrade or (
                marker.is_file()
                and key.is_file()
                and copy.is_file()
                and key.read_bytes() == copy.read_bytes()
            ):
                continue
            rotate(key)
        if uids and upgrade:
            # This records file replacement only. A failed deploy retries with this pair.
            marker.touch(mode=0o600, exist_ok=True)
        yield apply_services(private)


# A hire makes several requests. Avoid a 7-12 second cold start between them.
# Longer waits retain idle memory. Before tuning, time back-to-back calls in a hire.
GRACE = 120


def start_dashboard(state: Path, uid: int) -> None:
    # Explicit service selection enables the admin profile. Dependencies
    # are already running; never recreate a worker for an admin call.
    compose(
        state,
        uid,
        "up",
        "-d",
        "--wait",
        "--wait-timeout",
        str(install_time.current().dashboard),
        "--no-deps",
        "--no-build",
        "--pull",
        "never",
    )


def start_for_approvals(private: Path, state: Path, uid: int) -> None:
    """Keep the Dashboard up when people answer approval prompts there."""
    if approvals.mode(private) != "off":
        start_dashboard(state, uid)


@contextmanager
def held(
    private: Path, state: Path, uid: int, *, dashboard: bool = True
) -> Iterator[None]:
    """Keep a worker running, and by default its Dashboard, while a caller uses it."""
    from control_plane.sandbox import worker_runtime

    path = directory(private, uid)
    with (path / "lease").open("a") as lease:
        deployment_lock.acquire(lease.fileno(), fcntl.LOCK_SH)
        try:
            with (path / "start").open("a") as start:
                deployment_lock.acquire(start.fileno(), fcntl.LOCK_EX)
                # Paperclip still needs admin access to finish retirement.
                if not dashboard and uid in capacity.retired_uids(private):
                    raise ValueError("Retired worker")
                worker_runtime.ensure_locked(private, state, uid, admin=dashboard)
                if dashboard:
                    start_dashboard(state, uid)
                else:
                    start_for_approvals(private, state, uid)
            yield
        finally:
            if dashboard:
                os.utime(lease.fileno())


@contextmanager
def replacing(
    private: Path, state: Path, uid: int, *, existing: bool
) -> Iterator[None]:
    """A zone change can replace the worker even outside an apply."""
    with exclusive(
        directory(private, uid),
        time.monotonic() + install_time.remaining(install_time.current().capacity),
    ):
        if existing:
            # Remove the stateless Dashboard container so replacing the worker
            # never leaves it attached to a deleted network namespace.
            compose(state, uid, "rm", "-f", "-s")
        try:
            yield
        except BaseException:
            # Report the deploy failure even if restoring approval prompts fails.
            try:
                if existing:
                    start_for_approvals(private, state, uid)
            except (
                OSError,
                ValueError,
                RuntimeError,
                subprocess.SubprocessError,
            ) as error:
                print(
                    f"Could not restart Dashboard for slot-{uid}: {error}",
                    file=sys.stderr,
                )
            raise


def _dashboard_present(state: Path, uid: int) -> bool:
    site = state / "paperclip/site.compose.yaml"
    return not site.is_file() or bool(
        capacity.defined_services(site.read_text(), [f"slot-{uid}-dashboard"])
    )


def _stop_if_idle(private: Path, state: Path, uid: int, lease: Path) -> bool:
    """Stop the slot Dashboard if approvals are off and grace expired.

    Returns True when the caller should release its stopper lock and exit.
    """
    if approvals.mode(private) != "off":
        return True
    if not _dashboard_present(state, uid):
        return True
    if time.time() >= lease.stat().st_mtime + GRACE:
        compose(state, uid, "stop")
        return True
    return False


def stop_idle(private: Path, state: Path, uid: int, *, wait: bool = False) -> None:
    path = directory(private, uid)
    lease = path / "lease"
    with (path / "stopper").open("a") as stopper:
        if wait:
            # systemd accepts 64 connections by default. Keep only one sleeper
            # per slot so a burst of admin calls leaves room for hires.
            try:
                fcntl.flock(stopper, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return
        while approvals.mode(private) == "off":
            if wait:
                time.sleep(max(0, lease.stat().st_mtime + GRACE - time.time()))
            try:
                with exclusive(path, 0):
                    if _stop_if_idle(private, state, uid, lease):
                        # Release the stopper before returning so the next caller
                        # can become the waiter immediately.
                        stopper.close()
                        return
            except Busy:
                if wait:
                    # After grace, one waiter per slot retries at most 60 times
                    # per minute until release. A stuck call has no fixed bound.
                    time.sleep(1)
            if not wait:
                return


def serve(private: Path, state: Path, port: int) -> None:
    uid = next((uid for uid, _, admin in team.slots(private) if admin == port), None)
    if uid is None:
        raise ValueError("Unknown Dashboard port")
    with held(private, state, uid):
        try:
            print("ready", flush=True)
            sys.stdin.read(1)  # EOF releases the lease even if the client crashed.
        except (BrokenPipeError, ConnectionResetError):
            # A cold start can outlast the plugin deadline. Keep the retry warm.
            pass
    # The caller has released its lease. Idle cleanup has its own timeout.
    install_time.request_deadline.set(None)
    stop_idle(private, state, uid, wait=True)


@contextmanager
def client(private: Path, port: int) -> Iterator[None]:
    # Let the per-connection service wait out the grace period, not the caller.
    path = private / "team" / team.CAPACITY_SOCKET
    if not path.exists():
        yield  # Older installs have no socket and always run the Dashboard.
        return
    with socket.socket(socket.AF_UNIX) as connection:
        connection.settimeout(install_time.current().capacity)
        connection.connect(str(path))
        connection.sendall(f"admin {port}\n".encode())
        with connection.makefile("rb") as reply:
            if reply.readline(24) != b"ready\n":
                raise RuntimeError("Dashboard did not start")
            yield


def dashboard_settings(mode: str) -> dict[str, Any]:
    # About 206 MiB measured at startup. Leave room for short admin bursts.
    # Hitting these caps can kill the Dashboard or prevent a fork mid-call.
    # Before tuning, sample peak memory and process counts with docker stats during a hire.
    limits = {"mem_limit": "512m", "pids_limit": 256}
    if mode != "off":
        # People must be able to answer approval prompts while agents run.
        return {**limits, "restart": "unless-stopped"}
    return {**limits, "profiles": ["admin"], "restart": "no"}


def render_profiles(path: Path, workers: list[str], parked: set[str]) -> dict[str, Any]:
    overlay: dict[str, Any] = json.loads(path.read_text())
    for name in workers:
        # Park the volume setup step too. `docker compose up --wait` accepts its
        # normal exit only while a started service depends on it, so on its own
        # it would fail the whole apply.
        for service in (name, f"{name}-store"):
            definition = overlay["services"].get(service)
            if definition is None:
                continue
            if name in parked:
                definition["profiles"] = ["parked"]
            elif definition.get("profiles") == ["parked"]:
                del definition["profiles"]
    return overlay


def apply_services(private: Path) -> list[str]:
    from control_plane.sandbox import worker_runtime

    path = private / "paperclip.compose.json"
    workers = team.workers(private)
    if not workers or not path.is_file():
        return []
    parked = {f"slot-{uid}" for uid in worker_runtime.parked(private)}
    mode = approvals.mode(private)
    if mode != "off" and parked.intersection(workers):
        raise RuntimeError("Wake parked workers before enabling approvals")
    overlay = render_profiles(path, workers, parked)
    services = [worker for worker in workers if worker not in parked]
    for worker in workers:
        name = worker + "-dashboard"
        dashboard = overlay["services"].get(name)
        if dashboard is not None:
            dashboard.pop("profiles", None)
            dashboard.update(dashboard_settings(mode))
            if mode != "off":
                services.append(name)
    settings.atomic_json(path, overlay)
    return services


def clear_profiles_and_wake(private: Path, state: Path) -> None:
    """Call after disabling parking and before saving the new approval mode."""
    from control_plane.sandbox import worker_runtime, zone_placement

    with team.deployment_lock(private):
        with locked_slots(private) as uids:
            workers = team.workers(private)
            site = state / "paperclip/site.compose.yaml"
            deployed: set[str] = set()
            for path in (private / "paperclip.compose.json", site):
                if path.is_file():
                    overlay = render_profiles(path, workers, set())
                    settings.atomic_json(path, overlay)
                    if path == site:
                        deployed.update(overlay["services"])

            # Wake only what Campo parked. Leave crashed workers, research relays and
            # incomplete hires for the deploy: this apply may be their repair.
            zones = zone_placement.zones(private / "team")
            retired = set(capacity.retired_uids(private))
            cold = []
            for uid in worker_runtime.parked(private):
                if (
                    uid in uids
                    and uid not in retired
                    and f"slot-{uid}" in deployed
                    and zones.get(uid) != team.ZONE_RESEARCH
                    and not worker_runtime.worker_status(state, uid).startswith(
                        "running"
                    )
                ):
                    cold.append(uid)
                else:
                    worker_runtime.mark(private, uid, stopped=False)

        def wake(uid: int) -> None:
            try:
                with held(private, state, uid, dashboard=False):
                    pass
            except (
                OSError,
                ValueError,
                RuntimeError,
                subprocess.SubprocessError,
            ) as error:
                # Keep the mark, or the next apply would not wake this worker first.
                worker_runtime.mark(private, uid, stopped=True)
                raise RuntimeError(f"Could not wake slot-{uid}") from error

        waits = install_time.current()
        if ((len(cold) + 1) // 2) * COLD_SECONDS > waits.total - waits.service:
            raise RuntimeError(
                f"Raise {install_time.ENV} to allow worker wakes and apply"
            )

        # Match the guest-wide start limit so a full pool fits the apply budget.
        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(wake, cold))


def apply_slot_settings(vars_: dict[str, Any], tools: Path) -> None:
    from control_plane.sandbox import compute, experiments, install

    private = install.PRIVATE
    with maintenance(private, install.STATE, upgrade=False) as services:
        services.extend(compute.active_services(private))
        services.extend(experiments.active_services(private))
        if not services and team.workers(private):
            # Never pass an empty selection to Compose. A later wake still needs
            # the updated mounts, limits and image in the deployed overlay.
            settings.atomic_text(
                install.STATE / "paperclip/site.compose.yaml",
                (private / "paperclip.compose.json").read_text(),
            )
        team.apply_slot_settings(private, vars_, tools, services)


def sweep(private: Path, state: Path) -> int:
    status = 0
    for uid, _, _ in team.slots(private):
        try:
            stop_idle(private, state, uid)
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
            print(f"Could not stop Dashboard for slot-{uid}: {error}", file=sys.stderr)
            status = 1
    return status


def sweep_units(root: Path, private: Path, state: Path) -> tuple[str, str]:
    sweep = f"""[Service]
Type=oneshot
User={getpass.getuser()}
WorkingDirectory={root}
ExecStart=/usr/bin/python3 -m control_plane.sandbox.capacity {private} {state} sweep
UMask=0077
NoNewPrivileges=true
# Pass the configured timeout to timer-triggered dashboard_lease.sweep() runs;
# removing this silently falls back to the default stop timeout on slow hosts.
Environment={install_time.ENV}={install_time.current().total}
"""
    # A failed start or killed waiter can leave a Dashboard behind. Allow about
    # 15 minutes after it becomes idle to avoid frequent Compose calls per slot.
    # Before shortening this, check that a sweep skips every active lease.
    timer = """[Timer]
OnBootSec=15min
OnUnitActiveSec=15min

[Install]
WantedBy=timers.target
"""
    return sweep, timer
