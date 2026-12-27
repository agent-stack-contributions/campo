"""Restore a sandbox from the snapshot saved before an update.

Kept apart from lifecycle so the apply journal stays within the
500-line module limit; callers pass the VM explicitly.
"""

import json
import re
from typing import TYPE_CHECKING

from control_plane.sandbox import hold, settings
from control_plane.sandbox.shutdown import shutdown_for_restore

if TYPE_CHECKING:
    from control_plane.sandbox.cli import Sandbox

SNAPSHOT_MODES = {"upgrade", "vault"}


def snapshot_tag(value: str) -> str:
    if not re.fullmatch(r"campo-[0-9a-f]{32}", value):
        raise ValueError("Invalid Campo upgrade snapshot name.")
    return value


def clear_completed(lab: "Sandbox") -> None:
    # A process can exit after the atomic state publish but before journal removal.
    if lab.state.exists() and lab.pending.exists():
        pending = json.loads(lab.pending.read_text())
        if pending.get("publish_ready") and pending["target"] == lab.read():
            lab.pending.unlink()


def recover_snapshot(lab: "Sandbox", tag: str) -> None:
    old = lab.read()
    raw = lab.read_raw()
    if lab.instance_status() == "Running":
        # A restore cancels live runs and proceeds even if Paperclip does
        # not answer; work written since the snapshot is discarded.
        print(
            "Restoring the previous snapshot. Live Paperclip runs are "
            "cancelled and work since the snapshot is discarded. What they "
            "already did outside the sandbox is not undone.",
            flush=True,
        )
        shutdown_for_restore(lab)
    lab.run("snapshot", "apply", lab.name, "--tag", snapshot_tag(tag))
    # Boot replays the guest's saved container start order before checking ports.
    lab.boot(old, resize=True)
    lab.resume(old)
    lab.check_ready(old, restoring=True)
    if old.get("access"):
        lab.publish_access(old)
    # A recovery is not an apply: keep the saved layout until one succeeds.
    settings.atomic_json(lab.state, raw | {"recovery_snapshot": tag})
    lab.pending.unlink()
    # The snapshot carries the hold, so queued work starts only now.
    hold.release(lab)


def recover(lab: "Sandbox") -> None:
    clear_completed(lab)
    if lab.state.exists() and not lab.pending.exists() and hold.record(lab).exists():
        # Interrupted before the update was journalled, or while ending the hold.
        if lab.instance_status() != "Running":
            lab.boot(lab.read())
        lab.resume(lab.read())  # The drain may have stopped services already.
        hold.release(lab)
        return
    if not lab.state.exists() or not lab.pending.exists():
        raise RuntimeError("No interrupted update to recover.")
    pending = json.loads(lab.pending.read_text())
    if pending["mode"] not in SNAPSHOT_MODES:
        raise RuntimeError(
            "This was not an upgrade. Retry apply with the reviewed YAML."
        )
    if not pending.get("snapshot"):
        raise RuntimeError(
            "Use the Campo version that started this upgrade to restore its backup."
        )
    recover_snapshot(lab, pending["snapshot"])
    lab.urls()
