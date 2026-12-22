"""The sandbox deployment lock shared by capacity, staff and install steps."""

import fcntl
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from control_plane.sandbox import install_time

_HELD = threading.local()


def acquire(fd: int, mode: int) -> None:
    """Count lock contention against the socket caller's time limit."""
    if install_time.request_deadline.get() is None:
        fcntl.flock(fd, mode)
        return
    while True:
        delay = install_time.remaining(0.2)
        try:
            fcntl.flock(fd, mode | fcntl.LOCK_NB)
            return
        except BlockingIOError:
            time.sleep(delay)


@contextmanager
def deployment_lock(private: Path, *, blocking: bool = True) -> Iterator[None]:
    """Hold the sandbox deployment lock, re-entrant within one thread.

    `staff remove` takes the lock around retirement and calls capacity.retire
    inside it; flock on a second descriptor of the same file would deadlock.
    """
    path = (private / "team-deployment.lock").resolve()
    held = _HELD.__dict__.setdefault("paths", {})
    if path in held:
        held[path] += 1
        try:
            yield
        finally:
            held[path] -= 1
        return
    with path.open("a") as lock:
        if blocking:
            acquire(lock.fileno(), fcntl.LOCK_EX)
        else:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        held[path] = 1
        try:
            yield
        finally:
            del held[path]
