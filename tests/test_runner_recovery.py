"""Check that a failed apply brings back the Runner VM it removed, or says how to."""

import json
import os
import shutil
import subprocess
import sys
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


def test_a_failure_before_retirement_leaves_the_runner_alone(world, monkeypatch):
    lab, events = prepare_failing_update(world, monkeypatch, "prepare_update")
    with pytest.raises(RuntimeError, match="prepare_update broke") as error:
        lifecycle.apply(lab, Path("sandbox.yml"))
    assert "Runner VM" not in str(error.value)
    assert events == ["prepare_update-failed"]
    assert runner_vm.exists(lab)


@pytest.mark.parametrize("step", ["snapshot_before_update", "activate"])
def test_a_failed_update_creates_the_retired_runner_again(world, monkeypatch, step):
    # snapshot_before_update fails before the journal; activate is rolled back.
    lab, events = prepare_failing_update(world, monkeypatch, step)
    with pytest.raises(RuntimeError) as error:
        lifecycle.apply(lab, Path("sandbox.yml"))
    said = str(error.value)
    assert f"{step} broke" in said
    assert "The Runner VM is running again." in said
    assert events == ["retire", f"{step}-failed", ("create", OLD_ID)]
    assert runner_vm.exists(lab)
    assert not lab.pending.exists()
    # The inputs are kept, so the next apply can retire and create it again.
    assert runner_memory.load(lab) is not None


def test_a_failure_after_publishing_creates_the_runner_again(world, monkeypatch):
    lab, events = prepare_failing_update(world, monkeypatch, "print_apply_result")
    with pytest.raises(RuntimeError, match="print_apply_result broke") as error:
        lifecycle.apply(lab, Path("sandbox.yml"))
    assert "The Runner VM is running again." in str(error.value)
    assert events == [
        "retire",
        "snapshot",
        "activate",
        "print_apply_result-failed",
        ("create", OLD_ID),
    ]


def test_a_closed_output_pipe_does_not_stop_the_runner_coming_back(world, monkeypatch):
    lab, events = prepare_failing_update(world, monkeypatch, "print_apply_result")
    reader, writer = os.pipe()
    os.close(reader)
    closed = os.fdopen(writer, "w")
    # The pipe stays closed for the whole apply, including the recovery.
    saved = sys.stdout, sys.stderr
    sys.stdout = sys.stderr = closed

    def print_result(*_args):
        events.append("print")
        print("Sandbox test is ready.", flush=True)

    monkeypatch.setattr(lifecycle, "print_apply_result", print_result)
    try:
        with pytest.raises(RuntimeError) as error:
            lifecycle.apply(lab, Path("sandbox.yml"))
    finally:
        sys.stdout, sys.stderr = saved
        try:
            closed.close()
        except BrokenPipeError:
            pass
    said = str(error.value)
    assert said.startswith("[Errno 32] Broken pipe\n")
    assert isinstance(error.value.__cause__, BrokenPipeError)
    assert "The Runner VM is running again." in said
    assert events == ["retire", "snapshot", "activate", "print", ("create", OLD_ID)]
    assert runner_vm.exists(lab)
    assert runner_memory.load(lab) is not None


def test_a_kept_failure_says_to_recover_first(world, monkeypatch):
    lab, events = prepare_failing_update(world, monkeypatch, "activate")
    with pytest.raises(RuntimeError) as error:
        lifecycle.apply(lab, Path("sandbox.yml"), keep_failed=True)
    assert f"Run ./campo sandbox recover test, then {command(lab)}" in str(error.value)
    # The failed release is still in place, so no Runner is created against it.
    assert events == ["retire", "activate-failed"]
    assert not runner_vm.exists(lab)


def test_a_failed_rollback_says_to_recover_first(world, monkeypatch):
    lab, events = prepare_failing_update(world, monkeypatch, "activate")

    def broken_restore(*_args):
        raise RuntimeError("restore broke")

    monkeypatch.setattr(lifecycle, "recover_snapshot", broken_restore)
    with pytest.raises(RuntimeError) as error:
        lifecycle.apply(lab, Path("sandbox.yml"))
    said = str(error.value)
    assert "Recovery also failed: restore broke" in said
    assert f"Run ./campo sandbox recover test, then {command(lab)}" in said
    assert events == ["retire", "activate-failed"]


def test_a_runner_that_cannot_be_created_again_names_the_command(world, monkeypatch):
    lab, events = prepare_failing_update(world, monkeypatch, "snapshot_before_update")
    create = runner_vm.create

    def refuse(*_args):
        events.append("create-failed")
        raise RuntimeError("Start the Campo sandbox before starting a Runner VM.")

    monkeypatch.setattr(runner_vm, "create", refuse)
    with pytest.raises(RuntimeError) as error:
        lifecycle.apply(lab, Path("sandbox.yml"))
    said = str(error.value)
    assert said.startswith("snapshot_before_update broke\n")
    assert (
        "The Runner VM was removed and has not been created again. Creating it "
        "failed: Start the Campo sandbox before starting a Runner VM." in said
    )
    assert f"Fix that, then run {command(lab)}" in said
    assert events == ["retire", "snapshot_before_update-failed", "create-failed"]
    # A later apply that succeeds creates the VM from the kept inputs.
    monkeypatch.setattr(runner_vm, "create", create)
    monkeypatch.setattr(lifecycle, "snapshot_before_update", lambda *_a, **_k: None)
    events.clear()
    lifecycle.apply(lab, Path("sandbox.yml"))
    assert events[-1] == ("create", OLD_ID)


@pytest.mark.parametrize("removed", [True, False])
def test_a_failed_destroy_only_recreates_a_removed_runner(world, monkeypatch, removed):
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
    events.clear()
    with pytest.raises(RuntimeError, match="unregister broke") as error:
        lifecycle.apply(lab, Path("sandbox.yml"))
    # The sandbox was not stopped, so a removed VM is created again at once.
    assert ("The Runner VM is running again." in str(error.value)) is removed
    assert events == (["retire", ("create", OLD_ID)] if removed else [])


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


def test_output_may_fail_shields_child_processes_from_closed_os_pipe():
    r_out, w_out = os.pipe()
    r_err, w_err = os.pipe()
    os.close(r_out)
    os.close(r_err)
    saved_1 = os.dup(1)
    saved_2 = os.dup(2)
    try:
        os.dup2(w_out, 1)
        os.dup2(w_err, 2)
        with runner_memory.output_may_fail():
            proc = subprocess.run(
                [
                    sys.executable,
                    "-c",
                    "import sys; print('out', flush=True); "
                    "print('err', file=sys.stderr, flush=True)",
                ],
                check=False,
            )
            assert proc.returncode == 0
    finally:
        os.dup2(saved_1, 1)
        os.dup2(saved_2, 2)
        os.close(saved_1)
        os.close(saved_2)
        os.close(w_out)
        os.close(w_err)
