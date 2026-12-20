"""The sandbox deployment lock shared by capacity, staff and install steps."""

import fcntl
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

_HELD = threading.local()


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
        fcntl.flock(lock, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        held[path] = 1
        try:
            yield
        finally:
            del held[path]
