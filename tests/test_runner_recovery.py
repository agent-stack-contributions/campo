"""Check that apply says when a failed update leaves the sandbox without its Runner VM."""

import json
import shutil
from pathlib import Path

import pytest

from control_plane.sandbox import (
    diagnostics,
    lifecycle,
    runner_memory,
    runner_vm,
    settings,
    testenv,
    upgrade,
)
from tests.test_runner_memory import (
    BASE_ID,
    CONFIG,
    OLD_ID,
    fixture_world,
    stub_upgrade,
)

__all__ = ["fixture_world"]

# Keep the real destroy available when a fixture replaces it with an event stub.
REAL_RUNNER_DESTROY = runner_vm.destroy


def fail_step(monkeypatch, events, name):
    def fail(*_args, **_kwargs):
        events.append(f"{name}-failed")
        raise RuntimeError(f"{name} broke")

    monkeypatch.setattr(upgrade if name == "prepare_update" else lifecycle, name, fail)


def stub_rollback(monkeypatch, lab):
    """Let `fail_update` run, with the snapshot restore itself replaced."""
    monkeypatch.setattr(diagnostics, "collect", lambda *_a: lab.state.parent)
    monkeypatch.setattr(diagnostics, "remove_release", lambda *_a: None)
    monkeypatch.setattr(lifecycle, "recover_snapshot", lambda *_a: lab.pending.unlink())


def prepare_failing_update(world, monkeypatch, step):
    lab, args, events = world
    lab.state.write_text(json.dumps({"instance_id": "abc", **CONFIG}))
    runner_memory.dispatch(lab, args)
    stub_upgrade(monkeypatch, lab, events)
    stub_rollback(monkeypatch, lab)
    if step == "activate":
        # The real snapshot step records the tag that the rollback needs.
        def snapshot(_lab, _target, journal, **_k):
            journal["snapshot"] = "tag"
            settings.atomic_json(lab.pending, journal)

        monkeypatch.setattr(lifecycle, "snapshot_before_update", snapshot)
    fail_step(monkeypatch, events, step)
    events.clear()
    return lab, events


def command(lab):
    said = runner_memory.create_command(lab)
    assert said.startswith("./campo sandbox runner create test demo /")
    assert f"--base-image-id {BASE_ID}" in said
    return said


@pytest.mark.parametrize(
    "step", ["prepare_update", "snapshot_before_update", "activate"]
)
def test_a_failed_update_reports_runner_removal_only_after_retirement(
    world, monkeypatch, step
):
    lab, events = prepare_failing_update(world, monkeypatch, step)
    with pytest.raises(RuntimeError) as error:
        lifecycle.apply(lab, Path("sandbox.yml"))
    said = str(error.value)
    assert f"{step} broke" in said
    if step == "prepare_update":
        # Input preparation happens before Runner retirement.
        assert "The Runner VM was removed" not in said
        assert events == ["prepare_update-failed"]
    else:
        # Both snapshot creation and activation happen after retirement.
        assert "The Runner VM was removed and has not been created again." in said
        assert f"Run {command(lab)}" in said
        expected = (
            ["retire", "snapshot_before_update-failed"]
            if step == "snapshot_before_update"
            else ["retire", f"{step}-failed"]
        )
        assert events == expected
    # A later apply that succeeds creates the VM from the kept inputs.
    monkeypatch.setattr(
        upgrade if step == "prepare_update" else lifecycle, step, lambda *_a, **_k: None
    )
    events.clear()
    lifecycle.apply(lab, Path("sandbox.yml"))
    assert events[-1] == ("create", OLD_ID)


def test_a_kept_failure_says_to_recover_first(world, monkeypatch):
    lab, events = prepare_failing_update(world, monkeypatch, "activate")
    with pytest.raises(RuntimeError) as error:
        lifecycle.apply(lab, Path("sandbox.yml"), keep_failed=True)
    assert f"Run ./campo sandbox recover test, then {command(lab)}" in str(error.value)
    assert events == ["retire", "activate-failed"]


@pytest.mark.parametrize("removed", [True, False])
def test_a_failed_destroy_only_reports_a_removed_runner(world, monkeypatch, removed):
    lab, args, events = world
    lab.state.write_text(json.dumps({"instance_id": "abc", **CONFIG}))
    runner_memory.dispatch(lab, args)
    stub_upgrade(monkeypatch, lab, events)
    destroy = runner_vm.destroy

    def broken(*given, **named):
        if removed:
            destroy(*given, **named)
        raise RuntimeError("unregister broke")

    monkeypatch.setattr(runner_vm, "destroy", broken)
    with pytest.raises(RuntimeError, match="unregister broke") as error:
        lifecycle.apply(lab, Path("sandbox.yml"))
    assert ("The Runner VM was removed" in str(error.value)) is removed


def test_apply_unregisters_runner_before_stopping_sandbox(world, monkeypatch):
    lab, args, events = world
    lab.state.write_text(json.dumps({"instance_id": "abc", **CONFIG}))
    runner_memory.dispatch(lab, args)
    stub_upgrade(monkeypatch, lab, events)
    status = {"sandbox": "Running"}
    monkeypatch.setattr(lab, "instance_status", lambda: status["sandbox"])
    monkeypatch.setattr(runner_vm, "destroy", REAL_RUNNER_DESTROY)
    monkeypatch.setattr(runner_vm, "operation", lambda *_args: "op")

    def remove(target):
        events.append("runner-stop")
        shutil.rmtree(target)

    def enroll(_lab, request):
        events.append((request["action"], status["sandbox"]))

    def snapshot(_lab, _target, _journal, **_k):
        # Model the real snapshot stopping the sandbox after Runner retirement.
        status["sandbox"] = "Stopped"
        events.append(("snapshot", status["sandbox"]))

    monkeypatch.setattr(testenv, "remove", remove)
    monkeypatch.setattr(runner_vm, "enroll", enroll)
    monkeypatch.setattr(lifecycle, "snapshot_before_update", snapshot)
    events.clear()
    lifecycle.apply(lab, Path("sandbox.yml"))

    assert events == [
        "runner-stop",
        ("unregister", "Running"),
        ("snapshot", "Stopped"),
        "activate",
        ("create", OLD_ID),
    ]


def test_failed_runner_stop_leaves_sandbox_running_without_journal(world, monkeypatch):
    lab, args, events = world
    lab.state.write_text(json.dumps({"instance_id": "abc", **CONFIG}))
    runner_memory.dispatch(lab, args)
    stub_upgrade(monkeypatch, lab, events)
    status = {"sandbox": "Running"}
    monkeypatch.setattr(lab, "instance_status", lambda: status["sandbox"])
    monkeypatch.setattr(runner_vm, "destroy", REAL_RUNNER_DESTROY)

    def failed_remove(_target):
        raise RuntimeError("Runner stop failed")

    monkeypatch.setattr(testenv, "remove", failed_remove)
    events.clear()
    with pytest.raises(RuntimeError, match="Runner stop failed"):
        lifecycle.apply(lab, Path("sandbox.yml"))

    assert status["sandbox"] == "Running"
    assert not lab.pending.exists()
    assert events == []
