"""Check running workers without starting them or extending a Dashboard lease."""

import fcntl
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from control_plane.sandbox import dashboard_lease, worker_runtime
from control_plane.sandbox.doctor_result import Result
from control_plane.sandbox.install import STATE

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
        if uid in worker_runtime.parked(private) and worker_runtime.worker_status(
            STATE, uid
        ).partition(" ")[0] in {"exited", "created"}:
            yield PARKED
        else:
            yield ""


def skipped(service: str, subject: str, reason: str) -> Result:
    fix = (
        "Run doctor again when the worker is awake."
        if reason == PARKED
        else "Run doctor again after the change."
    )
    return Result(service, subject, True, reason, fix, skipped=True)
