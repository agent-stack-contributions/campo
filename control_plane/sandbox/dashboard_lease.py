"""Replace slot Dashboard tokens before an upgrade starts the services."""

import secrets
import subprocess
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from control_plane.sandbox import capacity, install_time, settings, team


def compose(state: Path, uid: int, *args: str) -> None:
    project = state / "paperclip"
    subprocess.run(  # noqa: S603 -- only registered slots and fixed Compose arguments
        [*capacity.compose_command(project), *args, f"slot-{uid}-dashboard"],
        cwd=project,
        check=True,
        stdout=sys.stderr,
        # Allow the same slow Docker response as a cold start, plus CLI overhead.
        timeout=install_time.current().dashboard + install_time.OVERHEAD,
    )


def rotate(key: Path) -> None:
    value = secrets.token_hex(32) + "\n"
    settings.atomic_text(key, value)
    # The slot user can read only the copy mounted in its own Dashboard.
    settings.atomic_text(key.with_suffix(".dashboard"), value, mode=0o444)


@contextmanager
def maintenance(private: Path, state: Path) -> Iterator[None]:
    """Exclude hires and removals during token replacement and deployment."""
    marker = private / "team/dashboard-tokens-rotated"
    # apply_sandbox already holds this re-entrant lock during upgrades.
    with team.deployment_lock(private):
        uids = sorted({uid for uid, _, _ in team.slots(private)})
        for uid in uids:
            key = private / "team/secrets" / f"dashboard-{uid}"
            copy = key.with_suffix(".dashboard")
            if (
                marker.is_file()
                and key.is_file()
                and copy.is_file()
                and key.read_bytes() == copy.read_bytes()
            ):
                continue
            # A restart can keep the old file mounted after atomic replacement.
            compose(state, uid, "rm", "-f", "-s")
            rotate(key)
        if uids:
            # This records file replacement only. A failed deploy retries with this pair.
            marker.touch(mode=0o600, exist_ok=True)
        yield
