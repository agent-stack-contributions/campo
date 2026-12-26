"""Read-only guest drain probe used before snapshot updates."""

import subprocess
from pathlib import Path
from typing import Any

from control_plane.sandbox.release import GUEST

IDLE_MODES = {"upgrade", "vault", "model", "packages"}


def run_guest(
    lab: Any,
    action: str,
    *args: str,
    capture_stderr: bool = False,
    timeout: int | None = None,
) -> None:
    """Run the standalone guest drain script without importing the guest module."""
    script = Path(__file__).with_name("drain_guest.py")
    options: dict[str, Any] = {"data": script.read_bytes()}
    if capture_stderr:
        options["capture_stderr"] = True
    if timeout is not None:
        options["timeout"] = timeout
    lab.guest(
        "python3",
        "-u",
        "-",
        action,
        f"{GUEST}/private/paperclip-password",
        *args,
        **options,
    )


def probe(lab: Any, mode: str) -> None:
    """Refuse an update when the guest is busy or a required agent is paused."""
    if mode not in IDLE_MODES:
        return
    try:
        run_guest(lab, "idle", "0", capture_stderr=True)
    except subprocess.CalledProcessError as error:
        stderr = error.stderr or b""
        if isinstance(stderr, bytes):
            stderr = stderr.decode("utf-8", errors="replace")
        detail = str(stderr).strip()
        message = "Update refused by the read-only Paperclip idle check."
        if detail:
            message += f" {detail}"
        message += " The Runner VM and services were left untouched."
        raise RuntimeError(message) from error
    except (OSError, subprocess.SubprocessError) as error:
        raise RuntimeError(
            "Update refused: the read-only Paperclip idle check could not run. "
            "The Runner VM and services were left untouched."
        ) from error
