"""Keep a slot Dashboard stopped while its worker or token changes."""

import fcntl
import secrets
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path

from control_plane.sandbox import capacity, install_time, settings, team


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
            raise RuntimeError(
                f"{path.name} is busy. Retry after profile changes finish."
            )
        time.sleep(0.2)


def compose(state: Path, uid: int, *args: str) -> None:
    project = state / "paperclip"
    subprocess.run(  # noqa: S603 -- only registered slots and fixed Compose arguments
        [*capacity.compose_command(project), *args, f"slot-{uid}-dashboard"],
        cwd=project,
        check=True,
        stdout=sys.stderr,
        timeout=install_time.current().dashboard + install_time.OVERHEAD,
    )


def rotate(key: Path) -> None:
    value = secrets.token_hex(32) + "\n"
    settings.atomic_text(key, value)
    # The slot user can read only the copy mounted in its own Dashboard.
    settings.atomic_text(key.with_suffix(".dashboard"), value, mode=0o444)


@contextmanager
def maintenance(private: Path, state: Path) -> Iterator[None]:
    """Drain admin calls before Compose can replace a worker network namespace."""
    marker = private / "team/dashboard-tokens-rotated"
    slots = team.slots(private)
    deadline = time.monotonic() + install_time.current().capacity
    with ExitStack() as stack:
        for uid, _, _ in sorted(slots):
            stack.enter_context(exclusive(directory(private, uid), deadline))
        for uid, _, _ in slots:
            key = private / "team/secrets" / f"dashboard-{uid}"
            copy = key.with_suffix(".dashboard")
            # A crash between renames leaves an unequal pair. Never accept it.
            if not marker.exists() or key.read_bytes() != copy.read_bytes():
                compose(state, uid, "stop")
                rotate(key)
        if slots:
            marker.touch(mode=0o600, exist_ok=True)
        yield
