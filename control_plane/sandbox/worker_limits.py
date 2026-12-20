"""Keep the same Compose limits for existing slots and later hires."""

import json
from pathlib import Path
from typing import Any

from control_plane.common.yaml_io import integer, mapping
from control_plane.sandbox.settings import atomic_json

DEFAULTS = {
    # A run plus git clone peaked at 857 MiB. Leave room for tests on a swapless VM.
    "mem_limit_mib": 1536,
    # Protect a normal run under contention without reserving the full ceiling.
    "mem_reservation_mib": 1228,
    # Linux counts threads too. Leave room above 89 tasks for CLI, git and test jobs.
    "pids_limit": 512,
}
# Compose ignores extension fields. Keep overrides even when no slots exist yet.
PENDING = "worker-limits-pending"
EXTENSION = "x-campo-worker-limits"


def parse(conf: dict[str, Any], *, managed: bool) -> dict[str, Any]:
    if "worker_limits" not in conf:
        return {}
    if not managed:
        raise ValueError("worker_limits requires managed Hermes")
    values = mapping(conf["worker_limits"], set(DEFAULTS), "worker_limits")
    for key, value in values.items():
        # Docker requires at least 6 MiB and stores byte counts as signed int64.
        memory = key.endswith("_mib")
        integer(
            value,
            6 if memory else 1,
            (2**43 if memory else 2**63) - 1,
            f"worker_limits.{key}",
        )
    limits = DEFAULTS | values
    if limits["mem_reservation_mib"] > limits["mem_limit_mib"]:
        raise ValueError("worker_limits.mem_reservation_mib exceeds mem_limit_mib")
    return {"worker_limits": values}


def compose(overlay: dict[str, Any]) -> dict[str, str | int]:
    limits = DEFAULTS | overlay.get(EXTENSION, {})
    return {
        "mem_limit": f"{limits['mem_limit_mib']}m",
        "mem_reservation": f"{limits['mem_reservation_mib']}m",
        "pids_limit": limits["pids_limit"],
    }


def reconcile(private: Path, request: dict[str, Any], *, retry: bool = False) -> bool:
    from control_plane.sandbox import team

    path = private / "paperclip.compose.json"
    if not path.exists():
        return False
    overlay = json.loads(path.read_text())
    previous = overlay.pop(EXTENSION, {})
    desired = request.get("worker_limits", {})
    if desired:
        overlay[EXTENSION] = desired
    changed = previous != desired
    limits = compose(overlay)
    for name in team.workers(private):
        worker = overlay["services"].get(name)
        if worker is None:
            continue
        if any(worker.get(k) != v for k, v in limits.items()):
            worker.update(limits)
            changed = True
    pending = private / PENDING
    if changed:
        # A model-only apply can otherwise skip Compose after an interrupted update.
        if retry:
            pending.touch(mode=0o600)
        atomic_json(path, overlay)
    return pending.is_file()
