"""Rollback helpers and volume removal for a retired sandbox slot."""

import subprocess
from collections.abc import Iterable
from pathlib import Path

from control_plane.sandbox import install_time

# Docker stops each container with its own 10 s grace period; a research slot
# has four containers (worker, Dashboard and two relay halves), so allow twice
# the install wait before treating a teardown as stuck.
TEARDOWN_SECONDS = install_time.OVERHEAD * 2

Snapshot = dict[Path, tuple[bytes, int] | None]


def snapshot(paths: Iterable[Path]) -> Snapshot:
    """Save each file and mode so a failed teardown can put it back."""
    saved: Snapshot = {}
    for path in paths:
        saved[path] = (
            (path.read_bytes(), path.stat().st_mode & 0o777) if path.is_file() else None
        )
    return saved


def restore(saved: Snapshot) -> None:
    """Atomically put saved files back after a failed teardown step."""
    for path, value in saved.items():
        if value is None:
            path.unlink(missing_ok=True)
            continue
        text, mode = value
        temporary = path.with_name(f".{path.name}.restore")
        try:
            temporary.write_bytes(text)
            temporary.chmod(mode)
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def remove_volumes(names: list[str]) -> None:
    """Remove the named Docker volumes, allowing a volume already gone.

    `docker volume rm` reports a missing volume as an error, which is normal
    on a re-run. Any other failure, such as `volume is in use`, is real and
    must stop the teardown.
    """
    result = subprocess.run(  # noqa: S603 -- fixed Docker subcommand and slot names
        ["docker", "volume", "rm", *names],  # noqa: S607 -- fixed Docker executable
        check=False,
        capture_output=True,
        text=True,
        timeout=install_time.OVERHEAD,
    )
    message = (result.stderr or "").strip()
    if result.returncode != 0 and (
        "in use" in message.lower() or "no such volume" not in message.lower()
    ):
        raise RuntimeError(f"Cannot remove slot volumes: {message}")
