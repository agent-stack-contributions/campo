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
        # Allow the same slow Docker response as a cold start, plus command overhead.
        # TimeoutExpired aborts the upgrade before deploy. During first rotation
        # the marker stays unwritten, so a retry rotates earlier slots again.
        # Before changing this, test removal on a busy host and retry after
        # a timeout partway through a multi-slot upgrade.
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
            if (
                marker.is_file()
                and key.is_file()
                and copy.is_file()
                and key.read_bytes() == copy.read_bytes()
            ):
                continue
            # A restart can keep the old file mounted after atomic replacement.
            if f"slot-{uid}-dashboard" in dashboards:
                compose(state, uid, "rm", "-f", "-s")
            rotate(key)
        if uids:
            # This records file replacement only. A failed deploy retries with this pair.
            marker.touch(mode=0o600, exist_ok=True)
        yield
