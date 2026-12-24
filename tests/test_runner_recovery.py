"""Check that a failed update doesn't leave the sandbox without its Runner VM."""

import json
from pathlib import Path

import pytest

from control_plane.sandbox import (
    diagnostics,
    lifecycle,
    runner_memory,
    runner_vm,
    settings,
)
from tests.test_runner_memory import CONFIG, OLD_ID, fixture_world, stub_upgrade

__all__ = ["fixture_world"]


def fail_step(monkeypatch, events, name):
    def fail(*_args):
        events.append(f"{name}-failed")
        raise RuntimeError(f"{name} broke")

    monkeypatch.setattr(lifecycle, name, fail)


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
        def snapshot(_lab, _target, journal):
            journal["snapshot"] = "tag"
            settings.atomic_json(lab.pending, journal)

        monkeypatch.setattr(lifecycle, "snapshot_before_update", snapshot)
    fail_step(monkeypatch, events, step)
    events.clear()
    return lab, events


@pytest.mark.parametrize("step", ["snapshot_before_update", "activate"])
def test_a_failed_update_recreates_the_runner(world, monkeypatch, capsys, step):
    lab, events = prepare_failing_update(world, monkeypatch, step)
    with pytest.raises(RuntimeError, match=f"{step} broke"):
        lifecycle.apply(lab, Path("sandbox.yml"))
    assert "The Runner VM is running again." in capsys.readouterr().err
    assert events == ["retire", f"{step}-failed", ("create", OLD_ID)]


@pytest.mark.parametrize("step", ["snapshot_before_update", "activate"])
def test_a_failed_recreate_after_a_failed_update_says_what_to_run(
    world, monkeypatch, capsys, step
):
    lab, events = prepare_failing_update(world, monkeypatch, step)
    create = runner_vm.create

    def broken(*_args):
        raise RuntimeError("no KVM")

    monkeypatch.setattr(runner_vm, "create", broken)
    with pytest.raises(RuntimeError, match=f"{step} broke"):
        lifecycle.apply(lab, Path("sandbox.yml"))
    said = capsys.readouterr().err
    assert "it is not back. Creating it again failed: no KVM" in said
    assert "runner create test" in said
    # A later apply that succeeds still has the inputs to create the VM from.
    monkeypatch.setattr(runner_vm, "create", create)
    monkeypatch.setattr(lifecycle, step, lambda *_a: None)
    events.clear()
    lifecycle.apply(lab, Path("sandbox.yml"))
    assert events[-1] == ("create", OLD_ID)


def test_recover_recreates_the_runner_after_a_kept_failure(world, monkeypatch, capsys):
    lab, events = prepare_failing_update(world, monkeypatch, "activate")
    with pytest.raises(RuntimeError, match="left in place"):
        lifecycle.apply(lab, Path("sandbox.yml"), keep_failed=True)
    assert "sandbox recover test creates it again" in capsys.readouterr().err
    assert events == ["retire", "activate-failed"]
    monkeypatch.setattr(lab, "urls", lambda: None)
    lifecycle.recover(lab)
    assert events[-1] == ("create", OLD_ID)


def test_a_failed_unregister_recreates_the_runner(world, monkeypatch, capsys):
    lab, args, events = world
    lab.state.write_text(json.dumps({"instance_id": "abc", **CONFIG}))
    runner_memory.dispatch(lab, args)
    stub_upgrade(monkeypatch, lab, events)
    destroy = runner_vm.destroy

    def destroy_then_fail(*given, **named):
        destroy(*given, **named)
        raise RuntimeError("unregister broke")

    monkeypatch.setattr(runner_vm, "destroy", destroy_then_fail)
    events.clear()
    with pytest.raises(RuntimeError, match="unregister broke"):
        lifecycle.apply(lab, Path("sandbox.yml"))
    assert "The Runner VM is running again." in capsys.readouterr().err
    assert events == ["retire", ("create", OLD_ID)]
