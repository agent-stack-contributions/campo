"""Hold new Paperclip runs from inside the VM for the length of an update.

Bundled by ``update_idle.guest_payload`` between drain_guest_common.py and
drain_guest.py, so it is standard-library only like them.
"""

import json
import subprocess
import time
from collections.abc import Callable

from control_plane.sandbox.drain_guest_common import (
    POLL_SECONDS,
    DrainError,
    Paperclip,
    has_live_runs,
)

DRAIN = "/api/instance/task-drain"
# The host treats this exit code as "this Paperclip cannot keep a hold".
NO_HOLD_EXIT = 3
# Two hours is the fallback for a hold that is never sealed: long enough
# for the drain, Runner retirement and seal/snapshot steps that follow
# `hold`, but finite, so a command that dies before `seal` (or a
# non-snapshot update) does not leave new runs held indefinitely.
# Shorter and the hold can expire before `seal`, letting new runs start
# before the snapshot; longer and a dead command blocks new runs for
# longer before the hold ends by itself. Before changing it, run
# tests/test_sandbox_hold_guest.py and tests/test_sandbox_hold_update.py
# -- they mock the guest/server, so also verify a real hold expiring (and
# a sealed hold not expiring) on a VM, and update the "within two hours"
# message in `hold` with it.
HOLD_LIMIT_MS = 2 * 60 * 60 * 1000
TIMER_PASSES = ("campo-delivery-reconcile.service", "campo-delivery-merge.service")


def supports_hold(api: Paperclip) -> bool:
    """Whether this Paperclip keeps a drain across a restart."""
    try:
        status = api.call(DRAIN)
    except Exception:  # an older server, or no answer: never claim a hold
        return False
    return isinstance(status, dict) and "saved" in status


def timer_pass_running() -> bool:
    """A delivery pass that started before the hold may still open work."""
    # Local `is-active` normally answers in milliseconds. The 10-second cap
    # stops a hung systemctl stalling the hold's poll loop; a timeout raises
    # out of `hold`, which ends the hold and refuses the update. Lower and a
    # merely slow systemctl aborts a good hold; higher and a hung one delays
    # every poll. No test covers this timeout (tests mock
    # `timer_pass_running`), so verify a slow systemctl before changing it.
    states = subprocess.run(  # noqa: S603 -- fixed unit names
        ["/usr/bin/systemctl", "is-active", *TIMER_PASSES],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    ).stdout.split()
    return bool({"active", "activating", "deactivating"} & set(states))


def _start(api: Paperclip, ttl: int | None, what: str) -> None:
    api.call(DRAIN, {"ttlMs": ttl})
    status = api.call(DRAIN)
    if not (status.get("draining") and status.get("saved")):
        raise DrainError(f"Paperclip did not confirm {what}.")
    if ttl is None and status.get("expiresAt") is not None:
        raise DrainError("Paperclip did not remove the hold's time limit.")


def release(api: Paperclip) -> None:
    api.call(DRAIN, method="DELETE")
    print("New Paperclip runs start again.", flush=True)


def hold(
    api: Paperclip, timeout: int, deadline: float, check_agents: Callable[[], None]
) -> None:
    """Hold new runs, wait for running work, then check the agents again.

    A negative timeout (``--force``) holds without waiting. Any refusal ends
    the hold before it is reported.
    """
    if not supports_hold(api):
        raise SystemExit(NO_HOLD_EXIT)
    try:
        _start(api, HOLD_LIMIT_MS, "the hold")
        print("New Paperclip runs are held.", flush=True)
        while timeout >= 0 and (has_live_runs(api) or timer_pass_running()):
            remaining = deadline - time.monotonic()
            if remaining <= 0 or timeout == 0:
                raise DrainError(f"Paperclip did not drain within {timeout} seconds.")
            time.sleep(min(POLL_SECONDS, remaining))
        check_agents()
    except BaseException:
        try:
            release(api)
        except Exception as error:
            print(
                f"Could not end the hold ({json.dumps(str(error))}); "
                "it ends by itself within two hours.",
                flush=True,
            )
        raise


def seal(api: Paperclip) -> None:
    """Remove the time limit, so a snapshot keeps the hold however old it is."""
    _start(api, None, "the hold without a time limit")
