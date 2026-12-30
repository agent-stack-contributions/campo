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
    REQUEST_SECONDS,
    DrainError,
    Paperclip,
    has_live_runs,
    held_drain,
    is_saved_hold,
)

DRAIN = "/api/instance/task-drain"
# The host treats this exit code as "this Paperclip cannot keep a hold".
NO_HOLD_EXIT = 3
# Refused before POST: the host must not release an unrelated drain.
REFUSED_BEFORE_HOLD = 4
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
# Ending the hold after a refusal gets its own budget, because the refusal
# is often the drain deadline itself running out, and `Paperclip.call`
# sends nothing once that deadline has passed (GH #424). Two request
# timeouts cover one DELETE that answers slowly; the host gives the guest
# HOST_MARGIN_SECONDS (120) beyond the drain timeout, so this fits inside
# it. Shorter and a slow but working Paperclip leaves the hold in place;
# longer only delays the refusal message. tests/test_sandbox_hold_guest.py
# covers a release after an expired deadline.
RELEASE_SECONDS = 2 * REQUEST_SECONDS
TIMER_PASSES = ("campo-delivery-reconcile.service", "campo-delivery-merge.service")


def supports_hold(api: Paperclip, *, for_probe: bool = False) -> bool:
    """Whether this Paperclip keeps a drain across a restart."""
    try:
        status = api.call(DRAIN)
    except Exception:  # an older server, or no answer: never claim a hold
        return False
    if not isinstance(status, dict):
        return False
    # Capability alone cannot protect work under an existing unsaved drain.
    if for_probe and status.get("draining"):
        return is_saved_hold(status)
    return "saved" in status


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
    if not isinstance(status, dict) or not is_saved_hold(status):
        raise DrainError(f"Paperclip did not confirm {what}.")
    if ttl is None and status.get("expiresAt") is not None:
        raise DrainError("Paperclip did not remove the hold's time limit.")


def release(api: Paperclip) -> None:
    api.call(DRAIN, method="DELETE")
    print("New Paperclip runs start again.", flush=True)


def _check_unheld(api: Paperclip) -> None:
    # The idle probe may have deferred to us. Check once without deferring
    # before allowing Runner retirement on the legacy path.
    try:
        busy = has_live_runs(api, require_status=True)
    except Exception as error:
        print("Could not check for live Paperclip runs.", flush=True)
        raise SystemExit(REFUSED_BEFORE_HOLD) from error
    if busy:
        print("Paperclip has live runs and no confirmed hold.", flush=True)
        raise SystemExit(REFUSED_BEFORE_HOLD)


def _wait_for_idle(api: Paperclip, timeout: int, deadline: float) -> None:
    while timeout >= 0:
        if timeout > 0 and deadline - time.monotonic() <= 0:
            raise DrainError(f"Paperclip did not drain within {timeout} seconds.")
        try:
            busy = has_live_runs(api, require_hold=True) or timer_pass_running()
        except TimeoutError:
            if deadline - time.monotonic() <= 0:
                raise DrainError(
                    f"Paperclip did not drain within {timeout} seconds."
                ) from None
            raise
        if not busy:
            return
        remaining = deadline - time.monotonic()
        if remaining <= 0 or timeout == 0:
            raise DrainError(f"Paperclip did not drain within {timeout} seconds.")
        time.sleep(min(POLL_SECONDS, remaining))


def hold(
    api: Paperclip, timeout: int, deadline: float, check_agents: Callable[[], None]
) -> None:
    """Hold new runs, wait for running work, then check the agents again.

    A negative timeout (``--force``) holds without waiting. Any refusal ends
    the hold before it is reported.
    """
    if not supports_hold(api):
        if timeout >= 0:
            _check_unheld(api)
        raise SystemExit(NO_HOLD_EXIT)
    try:
        _start(api, HOLD_LIMIT_MS, "the hold")
        print("New Paperclip runs are held.", flush=True)
        _wait_for_idle(api, timeout, deadline)
        check_agents()
        # Readiness takes time, and --force skips the polling loop entirely.
        if held_drain(api) is None:
            raise DrainError("Paperclip lost the saved hold during readiness checks.")
    except BaseException:
        _release_after_refusal(api)
        raise


def _release_after_refusal(api: Paperclip) -> None:
    # The guest exits right after a refusal, so nothing else uses this
    # client's deadline once it is extended here.
    try:
        api.deadline = max(api.deadline, time.monotonic() + RELEASE_SECONDS)
        release(api)
    except Exception as error:
        reason = str(error)
        if not reason and isinstance(error, TimeoutError):
            reason = f"no answer within {RELEASE_SECONDS} seconds"
        # A timed-out DELETE may still have reached Paperclip, so do not
        # claim the hold remains. The host tries `release` once more.
        print(
            "Could not confirm that the hold ended "
            f"({json.dumps(reason or type(error).__name__)}); "
            "Campo tries once more, and otherwise it ends by itself "
            "within two hours.",
            flush=True,
        )


def seal(api: Paperclip) -> None:
    """Remove the time limit, so a snapshot keeps the hold however old it is."""
    _start(api, None, "the hold without a time limit")
