"""Drain and shutdown steps for a sandbox VM, taking the VM as an argument.

Kept apart from ``vm.SandboxVM`` so that class stays within the pylint
line and public-method limits; callers pass the VM explicitly, as
``update_idle.run_guest`` does.
"""

import subprocess
from typing import Any

from control_plane.sandbox.update_idle import run_guest

# A restore cancels live runs and waits at most this long for them to stop.
# Raising this only delays the restore: the guest is powered off and the
# snapshot applied regardless once the wait expires, so extra seconds buy
# at most a longer graceful shutdown for runs poweroff would kill anyway.
# shutdown_for_restore passes the host Lima timeout explicitly as this
# wait plus RESTORE_CANCEL_HOST_MARGIN_SECONDS (sign-in shell and Docker
# discovery before the guest deadline starts), so the guest deadline --
# not the 2700s COMMAND_TIMEOUT default -- bounds the cancel step.
# Before changing it, test that a stuck run still waits the full new
# value and then returns (tests/test_sandbox_restore_cancel.py), that a
# failed cancel POST is retried, and that shutdown_for_restore still
# powers off and passes the new value and host timeout through.
RESTORE_CANCEL_WAIT_SECONDS = 60
# Margin over RESTORE_CANCEL_WAIT_SECONDS for the sign-in shell and
# Docker discovery that run before the guest cancel deadline starts.
RESTORE_CANCEL_HOST_MARGIN_SECONDS = 30


def drain_command(
    lab: Any,
    action: str,
    *args: str,
    capture_stderr: bool = False,
    timeout: int | None = None,
) -> None:
    run_guest(lab, action, *args, capture_stderr=capture_stderr, timeout=timeout)


def quiesce(lab: Any) -> None:
    """Wait for all live Paperclip runs to finish, or refuse a planned halt."""
    if lab.drain_options.force:
        print(
            "Skipping Paperclip drain (--force); active work may be interrupted.",
            flush=True,
        )
        return
    try:
        drain_command(lab, "drain", str(lab.drain_options.timeout))
    except subprocess.SubprocessError as error:
        raise RuntimeError(
            "Paperclip drain not confirmed. Sandbox left running. "
            "Retry with --drain-timeout or use --force to stop anyway."
        ) from error


def shutdown_for_snapshot(lab: Any) -> None:
    quiesce(lab)
    lab.poweroff()


def shutdown_for_restore(lab: Any) -> None:
    """Power off for a restore, cancelling live runs best-effort first.

    Unlike quiesce, this never refuses or waits on Paperclip: the guest
    is powered off and the snapshot applied even when a run will not
    stop or Paperclip does not answer.
    """
    print(
        "Cancelling live Paperclip runs before restoring "
        f"(up to {RESTORE_CANCEL_WAIT_SECONDS} seconds).",
        flush=True,
    )
    try:
        drain_command(
            lab,
            "cancel",
            str(RESTORE_CANCEL_WAIT_SECONDS),
            timeout=(RESTORE_CANCEL_WAIT_SECONDS + RESTORE_CANCEL_HOST_MARGIN_SECONDS),
        )
    except (OSError, subprocess.SubprocessError) as error:
        # Includes subprocess.TimeoutExpired from lab.run: power off
        # regardless, as the guest cancel is best-effort only.
        print(
            f"Run cancellation did not complete ({error}); restoring anyway.",
            flush=True,
        )
    lab.poweroff()
