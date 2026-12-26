"""Read-only guest drain probe used before snapshot updates."""

import subprocess
from pathlib import Path
from typing import Any

from control_plane.sandbox.release import GUEST

IDLE_MODES = {"upgrade", "vault", "model", "packages"}


def guest_payload() -> bytes:
    """Bundle the guest drain script and its shared helpers for stdin.

    The guest has no Campo checkout, so ``drain_guest.py`` cannot import
    ``drain_guest_common`` there. Send the common helpers first, then
    ``drain_guest.py`` with that import stripped, as one self-contained,
    standard-library-only script.
    """
    here = Path(__file__).parent
    common = (here / "drain_guest_common.py").read_text(encoding="utf-8")
    main = (here / "drain_guest.py").read_text(encoding="utf-8")
    stripped_lines: list[str] = []
    skipping = False
    for line in main.splitlines(True):
        if not skipping and line.startswith(
            "from control_plane.sandbox.drain_guest_common import"
        ):
            skipping = "(" in line
            continue
        if skipping:
            skipping = line.strip() != ")"
            continue
        stripped_lines.append(line)
    stripped = "".join(stripped_lines)
    if "from control_plane" in stripped:
        raise RuntimeError("drain_guest.py must import drain_guest_common")
    return (common.rstrip() + "\n\n\n" + stripped).encode()


def run_guest(
    lab: Any,
    action: str,
    *args: str,
    capture_stderr: bool = False,
    timeout: int | None = None,
) -> None:
    """Run the standalone guest drain script without importing the guest module."""
    options: dict[str, Any] = {"data": guest_payload()}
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
