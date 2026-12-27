"""The host's side of the hold on new runs during an update.

The host records a hold before asking for it, so a later ``apply`` or
``recover`` can end one that an interrupted command left behind.
"""

import subprocess
from pathlib import Path
from typing import TYPE_CHECKING

from control_plane.sandbox import settings
from control_plane.sandbox.hold_guest import NO_HOLD_EXIT
from control_plane.sandbox.update_idle import run_guest

if TYPE_CHECKING:
    from control_plane.sandbox.cli import Sandbox

# Extra host time over the guest's own wait, for sign-in and Docker
# discovery before the guest deadline starts. `begin` adds it to the guest
# timeout; `seal` and `release` have no guest wait, so it is their whole
# Lima timeout. Too small and the host kills the guest before its own
# deadline (a hold or release that may still have succeeded reports as
# failed); too large and a stuck guest blocks the operator needlessly.
# Before changing it, run tests/test_sandbox_hold_update.py and
# tests/test_sandbox_hold_guest.py -- they mock the guest, so also verify
# the real sign-in plus Docker discovery time on a VM.
HOST_MARGIN_SECONDS = 120


def record(lab: "Sandbox") -> Path:
    return lab.state.parent / "hold.json"


def begin(lab: "Sandbox") -> bool:
    """Hold new runs and wait for running work. False: holds are unsupported."""
    timeout = -1 if lab.drain_options.force else lab.drain_options.timeout
    settings.atomic_json(record(lab), {"held": True})
    try:
        run_guest(
            lab, "hold", str(timeout), timeout=max(timeout, 0) + HOST_MARGIN_SECONDS
        )
    except subprocess.CalledProcessError as error:
        if error.returncode == NO_HOLD_EXIT:
            record(lab).unlink()
            print(
                "This sandbox's Paperclip cannot keep a hold across a restart. "
                "New runs are NOT held during this update.",
                flush=True,
            )
            return False
        end(lab)
        raise RuntimeError(
            "Update refused while holding new runs; see the reason above. "
            "The sandbox was not changed."
        ) from error
    except BaseException:
        end(lab)
        raise
    return True


def seal(lab: "Sandbox") -> None:
    """Remove the hold's time limit just before the snapshot."""
    run_guest(lab, "seal", "0", timeout=HOST_MARGIN_SECONDS)


def release(lab: "Sandbox") -> None:
    """End a recorded hold, or say how to end it later."""
    if not record(lab).exists():
        return
    try:
        run_guest(lab, "release", "0", timeout=HOST_MARGIN_SECONDS)
    except (OSError, subprocess.SubprocessError) as error:
        name = lab.name.removeprefix("campo-")
        raise RuntimeError(
            "New Paperclip runs are still held. Run "
            f"`./campo sandbox recover {name}` to end the hold."
        ) from error
    record(lab).unlink()


def release_after_apply(lab: "Sandbox") -> BaseException | None:
    """End the hold after a successful apply, deferring any failure.

    The upgrade is already applied, so a failed release must not skip
    recreating the Runner VM. Return the error for the caller to raise
    only after that restore; the record and its recover message stay.
    """
    try:
        release(lab)
    except Exception as error:
        # Print now: the caller raises only after restoring the Runner, and
        # a failed restore would otherwise discard this error and its
        # `sandbox recover` instruction.
        print(error, flush=True)
        return error
    return None


def end(lab: "Sandbox") -> None:
    """``release`` on a failure path: report, never hide the first error."""
    try:
        release(lab)
    except RuntimeError as error:
        print(error, flush=True)
