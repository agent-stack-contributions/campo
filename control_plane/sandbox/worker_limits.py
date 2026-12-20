"""Keep the same Compose limits for existing slots and later hires."""

import json
from pathlib import Path
from typing import Any

from control_plane.common.yaml_io import integer, mapping
from control_plane.sandbox.settings import atomic_json

# Before changing DEFAULTS or MINIMUMS, run a worker task with a git clone on a
# disposable sandbox. Compare memory.peak and pids.peak with the proposed limits.
DEFAULTS = {
    # A run plus git clone peaked at 857 MiB. Leave room for tests on a swapless VM.
    "mem_limit_mib": 1536,
    # Linux counts threads too. Leave room above 89 tasks for CLI, git and test jobs.
    "pids_limit": 512,
}
# Idle workers need about 306 MiB and 66 tasks. Leave room to start.
MINIMUMS = {"mem_limit_mib": 512, "pids_limit": 128, "mem_reservation_mib": 6}
# Mark interrupted applies so the next run retries Compose.
PENDING = "worker-limits-pending"
# Compose ignores extension fields. Keep overrides even when no slots exist yet.
EXTENSION = "x-campo-worker-limits"


def parse(conf: dict[str, Any], *, managed: bool) -> dict[str, Any]:
    if "worker_limits" not in conf:
        return {}
    if not managed:
        raise ValueError("worker_limits requires managed Hermes")
    values = mapping(conf["worker_limits"], set(MINIMUMS), "worker_limits")
    for key, value in values.items():
        # Docker requires at least 6 MiB and stores byte counts as signed int64.
        memory = key.endswith("_mib")
        integer(
            value,
            MINIMUMS[key],
            (2**43 if memory else 2**63) - 1,
            f"worker_limits.{key}",
        )
    limits = DEFAULTS | values
    if limits.get("mem_reservation_mib", 0) > limits["mem_limit_mib"]:
        raise ValueError("worker_limits.mem_reservation_mib exceeds mem_limit_mib")
    return {"worker_limits": values}


def compose(overlay: dict[str, Any]) -> dict[str, str | int]:
    limits = DEFAULTS | overlay.get(EXTENSION, {})
    memory = str(limits["mem_limit_mib"]) + "m"
    fields: dict[str, str | int] = {
        "mem_limit": memory,
        # Docker counts RAM plus swap here. Keep the cap if the guest gains swap.
        "memswap_limit": memory,
        "pids_limit": limits["pids_limit"],
    }
    # On cgroup v2, memory.low favors workers over shared services during reclaim.
    if "mem_reservation_mib" in limits:
        fields["mem_reservation"] = str(limits["mem_reservation_mib"]) + "m"
    return fields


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
        if "mem_reservation" not in limits and "mem_reservation" in worker:
            del worker["mem_reservation"]
            changed = True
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
