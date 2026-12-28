"""Update refusal must leave the Runner and snapshots untouched."""

import json
import subprocess
from unittest.mock import Mock

import pytest

from control_plane.sandbox import (
    cli,
    lifecycle,
    runner_memory,
    runner_vm,
    tool_preflight,
    update_idle,
    vault,
)


@pytest.mark.parametrize(
    ("role", "resume_time"),
    [
        ("Chief of Staff", "2026-12-26T15:00:00Z"),
        ("Board Secretary", "2026-12-26T16:00:00Z"),
    ],
)
def test_update_refusal_precedes_runner_and_snapshot_changes(
    tmp_path, monkeypatch, role, resume_time
):
    lab = cli.Sandbox("limactl", tmp_path, "campo-test")
    lab.state.write_text(json.dumps({"instance_id": "abc"}))
    destroy = Mock()
    snapshot = Mock()
    monkeypatch.setattr(lifecycle, "sandbox_settings", lambda *_args: {})
    monkeypatch.setattr(vault, "require_mounts", lambda *_args: None)
    monkeypatch.setattr(tool_preflight, "check", lambda _desired: {})
    monkeypatch.setattr(
        lifecycle, "operation", lambda _lab, _desired: ("upgrade", {"revision": "new"})
    )
    monkeypatch.setattr(
        lifecycle,
        "pending_target",
        lambda _lab, _mode, proposed, _desired: dict(proposed),
    )
    monkeypatch.setattr(lab, "validate_revision", lambda _revision: None)
    monkeypatch.setattr(lab, "release_source", lambda _revision: "/source")
    monkeypatch.setattr(lifecycle, "preflight_models", lambda _target: {})
    monkeypatch.setattr(runner_vm, "exists", lambda _lab: True)
    monkeypatch.setattr(runner_memory, "require", lambda *_args: None)
    monkeypatch.setattr(runner_vm, "destroy", destroy)
    monkeypatch.setattr(lifecycle, "snapshot_before_update", snapshot)

    def refuse(*_args, **_kwargs):
        raise subprocess.CalledProcessError(
            1,
            "drain_guest",
            stderr=(
                f"{role} is not active for the update: status is paused; "
                f"known resume time: {resume_time}\n"
            ).encode(),
        )

    monkeypatch.setattr(update_idle, "run_guest", refuse)

    with pytest.raises(RuntimeError) as failure:
        lifecycle.apply(lab, tmp_path / "sandbox.yml")

    message = str(failure.value)
    assert role in message
    assert "status is paused" in message
    assert resume_time in message
    destroy.assert_not_called()
    snapshot.assert_not_called()
