"""The Runner VM's recorded setup, for `campo sandbox doctor`.

`runner create` writes environment.json beside the VM before starting it:
the image IDs and tags the create was given. The record is intent, not
proof the boot loaded the image. Doctor reads it to find the Runner
without CAMPO_RUNNER_DOCKER_HOST; the VM has no inbound Docker path.
"""

import json
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING, Any

from control_plane.sandbox import testenv

if TYPE_CHECKING:
    from control_plane.sandbox.cli import Sandbox


def _directory(lab: "Sandbox") -> Path:
    return lab.state.with_suffix(f".{lab.read()['instance_id']}.runner")


def recorded_setup(lab: "Sandbox") -> dict[str, Any] | None:
    """The Runner VM's recorded setup, or None when no Runner VM was created."""
    try:
        target = _directory(lab)
    except (KeyError, OSError):
        return None
    record_path = target / "environment.json"
    if not record_path.is_file():
        return None
    try:
        value = json.loads(record_path.read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(value, dict) or value.get("role") != "runner":
        return None
    return value


def doctor_request(lab: "Sandbox") -> dict[str, Any] | None:
    """The recorded Runner setup for `campo sandbox doctor`, or None.

    Only the image IDs and tags doctor needs are forwarded; `running` stays
    None when the VM unit cannot be read, so doctor skips on a matching
    record instead of passing on the record alone.
    """
    record = recorded_setup(lab)
    if record is None:
        return None
    running: bool | None = None
    try:
        running = testenv.service_state(_directory(lab), "ActiveState") == "active"
    except (OSError, subprocess.CalledProcessError, ValueError, KeyError):
        running = None
    return {
        "record": {"images": record.get("images"), "tags": record.get("tags")},
        "running": running,
    }
