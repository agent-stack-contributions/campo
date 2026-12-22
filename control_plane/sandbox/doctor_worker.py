"""Check running workers without starting them or extending a Dashboard lease."""

import fcntl
import subprocess
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from control_plane.sandbox import dashboard_lease, worker_runtime
from control_plane.sandbox.doctor_result import Result
from control_plane.sandbox.install import STATE

UNKNOWN = "could not read worker status from Compose"
PARKED = "parked; not checked"


@contextmanager
def checking(private: Path, uid: int | None) -> Iterator[str]:
    if uid is None or not (private / "team").is_dir():
        yield ""
        return
    path = dashboard_lease.directory(private, uid)
    with (path / "lease").open("a") as lease:
        try:
            fcntl.flock(lease, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            yield "worker is being changed; run doctor again"
            return
        reason = ""
        if uid in worker_runtime.parked(private):
            try:
                status = worker_runtime.worker_status(STATE, uid)
            except (OSError, subprocess.SubprocessError):
                reason = UNKNOWN
            else:
                if status.partition(" ")[0] in {"exited", "created"}:
                    reason = PARKED
        yield reason


def unavailable(service: str, subject: str, reason: str) -> Result:
    if reason == UNKNOWN:
        return Result(
            service, subject, False, reason, "Check Docker and run doctor again."
        )
    fix = (
        "Run doctor again when the worker is awake."
        if reason == PARKED
        else "Run doctor again after the change."
    )
    return Result(service, subject, True, reason, fix, skipped=True)
