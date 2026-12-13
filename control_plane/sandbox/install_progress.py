"""Atomic first-install progress and guest-local install liveness."""

import fcntl
import json
import os
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from threading import Event, Thread
from typing import Protocol

from control_plane.sandbox.settings import atomic_json

STEPS = (
    "prepare",
    "guest-tools",
    "runtime-images",
    "services",
    "owner",
    "hermes",
    "finish",
)
JOURNAL = "install-progress.json"
LOCK = "install-progress.lock"
# Thirty seconds reassures operators during long builds without flooding logs.
HEARTBEAT_SECONDS = 30


@contextmanager
def installing(private: Path) -> Iterator[None]:
    # The kernel releases this lock even when the installer is killed or the VM reboots.
    fd = os.open(private / LOCK, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "r+") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        yield


def active(private: Path) -> bool:
    try:
        with (private / LOCK).open("rb") as stream:
            fcntl.flock(stream, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except FileNotFoundError:
        return False
    except BlockingIOError:
        return True
    return False


def heartbeat(stop: Event, label: str, started: float) -> None:
    while not stop.wait(HEARTBEAT_SECONDS):
        print(f"{label}: still running ({time.monotonic() - started:.0f}s)", flush=True)


@contextmanager
def record_step(private: Path, name: str, detail: str) -> Iterator[None]:
    label = f"Install [{STEPS.index(name) + 1}/{len(STEPS)}] {name}"
    journal = private / JOURNAL
    started = time.monotonic()
    record = {"step": name, "detail": detail, "state": "running"}
    atomic_json(journal, record)
    print(f"{label}: {detail}", flush=True)
    stop = Event()
    worker = Thread(target=heartbeat, args=(stop, label, started), daemon=True)
    worker.start()
    try:
        yield
    except BaseException:
        record["state"] = "failed"
        raise
    else:
        record["state"] = "completed"
    finally:
        stop.set()
        worker.join()
        atomic_json(journal, record)
        print(f"{label}: {record['state']}", flush=True)


def print_status(private: Path) -> None:
    running = active(private)
    if running:
        print("Setup is still in progress.", flush=True)
    else:
        print(
            "Setup is incomplete and not in progress. Retry sandbox apply to finish.",
            flush=True,
        )
    try:
        record = json.loads((private / JOURNAL).read_text())
    except FileNotFoundError:
        return
    except (OSError, ValueError):
        record = None
    if not isinstance(record, dict) or record.get("step") not in STEPS:
        print("Last install step is unavailable.", flush=True)
        return
    state = record.get("state")
    if state == "running" and not running:
        state = "interrupted"
    if state not in ("running", "interrupted", "completed", "failed"):
        state = "unknown"
    print(f"Last install step: {record['step']} ({state})", flush=True)


class StatusCommand(Protocol):
    def __call__(self, *argv: str, capture: bool) -> str: ...


def guest_status(private: Path, run: StatusCommand) -> None:
    from control_plane.sandbox.cache import show_image_receipt

    show_image_receipt(private)
    if not (private / "installed").is_file():
        print_status(private)
        return
    print(
        run("docker", "ps", "--format", "{{.Names}}: {{.Status}}", capture=True).strip()
    )
