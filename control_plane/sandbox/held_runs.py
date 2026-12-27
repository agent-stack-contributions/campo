"""The hold on new runs, as code inside the VM's checkout reads it."""

from typing import Any

from control_plane.sandbox.services import Api


def held_drain(api: Api) -> dict[str, Any] | None:
    """The status while a hold is on. Keep in step with ``drain_guest_common``."""
    try:
        status = api.call("/api/instance/task-drain")
    except Exception:  # no confirmed hold: queued runs keep counting
        return None
    if isinstance(status, dict) and status.get("draining") and status.get("saved"):
        return status
    return None
