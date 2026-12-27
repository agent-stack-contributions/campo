"""Check that apply brings the Runner VM back from the remembered inputs."""

import argparse
import hashlib
import io
import json
import subprocess
import tarfile
from pathlib import Path
from typing import Any

import pytest

from control_plane.sandbox import (
    cli,
    lifecycle,
    preflight,
    runner_memory,
    runner_vm,
    state,
    testenv,
    tidy,
    tool_preflight,
    upgrade,
    vault,
)

OLD_ID = "sha256:" + "c" * 64
NEW_ID = "sha256:" + "d" * 64
BASE_ID = "sha256:" + "b" * 64
CONFIG = {"actions": {"repositories": ["demo"]}}


def archive(file: Path, check_id: str) -> None:
    manifest = [
        {"Config": f"{image.split(':')[1]}.json", "RepoTags": [tag]}
        for image, tag in ((check_id, "check:pinned"), (BASE_ID, "base:pinned"))
    ]
    data = json.dumps(manifest).encode()
    info = tarfile.TarInfo("manifest.json")
    info.size = len(data)
    with tarfile.open(file, "w") as bundle:
        bundle.addfile(info, io.BytesIO(data))


def stub_qemu_img(monkeypatch: pytest.MonkeyPatch, changes: dict[str, Any]) -> None:
    """Answer `qemu-img info` for a standalone qcow2 disk, with the given changes."""
    info = {"format": "qcow2", "virtual-size": 2**30} | changes
    done = subprocess.CompletedProcess([], 0, stdout=json.dumps(info))
    monkeypatch.setattr(subprocess, "run", lambda *_a, **_k: done)


@pytest.fixture(name="world")
def fixture_world(monkeypatch, tmp_path):
    """A sandbox with one imported repository and a recorded check image pin."""
    lab = cli.Sandbox("limactl", tmp_path, "campo-test")
    monkeypatch.setattr(
        "control_plane.sandbox.update_idle.probe", lambda *_args, **_kwargs: None
    )
    lab.state.write_text(json.dumps({"instance_id": "abc"}))
    lab.repository_state.mkdir()
    (lab.repository_state / "demo.json").write_text(
        json.dumps({"ready": True, "operation": "op"})
    )
    pin = tmp_path / "check-image.yml"
    pin.write_text(f"check_image:\n  image_id: {OLD_ID}\n")
    monkeypatch.setattr(runner_vm, "CHECK_PIN", pin)
    disk = tmp_path / "disk.qcow2"
    disk.write_bytes(b"disk")
    Path(f"{disk}.sha256").write_text(hashlib.sha256(b"disk").hexdigest())
    binary = tmp_path / "forgejo-runner"
    binary.write_bytes(b"runner")
    monkeypatch.setattr(
        runner_vm,
        "runner_pin",
        lambda: {"version": "v1", "sha256": hashlib.sha256(b"runner").hexdigest()},
    )
    images = tmp_path / "images.tar"
    archive(images, OLD_ID)
    args = argparse.Namespace(
        runner_action="create",
        repository="demo",
        disk=disk,
        runner_binary=binary,
        images=images,
        check_image_id=OLD_ID,
        base_image_id=BASE_ID,
    )
    events: list[object] = []

    def create(_lab, given):
        events.append(("create", given.check_image_id))
        runner_vm.directory(lab).mkdir(exist_ok=True)
        (runner_vm.directory(lab) / "environment.json").write_text(
            json.dumps({"repository": given.repository})
        )

    def destroy(_lab, target, **_kwargs):
        events.append("retire")
        (target / "environment.json").unlink()
        target.rmdir()

    monkeypatch.setattr(runner_vm, "create", create)
    monkeypatch.setattr(runner_vm, "destroy", destroy)
    monkeypatch.setattr(testenv, "service_state", lambda *_a: "active")
    stub_qemu_img(monkeypatch, {})
    return lab, args, events


def stub_upgrade(monkeypatch, lab, events):
    """Run the real `apply` with the VM work replaced."""
    target = {"revision": "abc123", "instance_id": "abc", **CONFIG}
    stubs: dict[str, Any] = {
        "sandbox_settings": lambda *_a: {},
        "operation": lambda *_a: ("upgrade", target),
        "preflight_models": lambda _target: {},
        "snapshot_before_update": lambda *_a, **_k: events.append("snapshot"),
        "activate": lambda *_a: events.append("activate"),
        "print_apply_result": lambda *_a: None,
    }
    for name, stub in stubs.items():
        monkeypatch.setattr(lifecycle, name, stub)
    monkeypatch.setattr(vault, "require_mounts", lambda *_a: None)
    monkeypatch.setattr(vault, "folders", lambda *_a: [])
    monkeypatch.setattr(preflight, "require", lambda *_a: None)
    monkeypatch.setattr(tool_preflight, "check", lambda _d: None)
    monkeypatch.setattr(upgrade, "inputs", lambda *_a: None)
    monkeypatch.setattr(lab, "validate_revision", lambda _rev: None)
    monkeypatch.setattr(lab, "release_source", lambda _rev: "/src")
    monkeypatch.setattr(state, "backup", lambda _file: None)
    monkeypatch.setattr(tidy, "after_apply", lambda *_a: None)


def test_create_remembers_its_inputs_and_destroy_forgets_them(world, monkeypatch):
    lab, args, _events = world
    runner_memory.dispatch(lab, args)
    saved = runner_memory.load(lab)
    assert saved is not None
    assert saved["images"] == str(args.images)
    assert set(saved) == set(runner_memory.FIELDS)
    # The file must not look like another sandbox's record.
    assert not runner_memory.path(lab).match("campo-*.json")

    monkeypatch.setattr(runner_vm, "dispatch", lambda *_a: None)
    runner_memory.dispatch(lab, argparse.Namespace(runner_action="destroy"))
    assert runner_memory.load(lab) is None


def test_apply_recreates_the_runner_from_remembered_inputs(world, monkeypatch):
    lab, args, events = world
    runner_memory.dispatch(lab, args)
    events.clear()
    stub_upgrade(monkeypatch, lab, events)
    lifecycle.apply(lab, Path("sandbox.yml"))
    assert events == ["retire", "snapshot", "activate", ("create", OLD_ID)]


def test_a_new_pin_needs_only_a_new_archive(world, monkeypatch):
    lab, args, events = world
    runner_memory.dispatch(lab, args)
    events.clear()
    runner_vm.CHECK_PIN.write_text(f"check_image:\n  image_id: {NEW_ID}\n")
    archive(args.images, NEW_ID)
    stub_upgrade(monkeypatch, lab, events)
    lifecycle.apply(lab, Path("sandbox.yml"))
    assert events[-1] == ("create", NEW_ID)
    saved = runner_memory.load(lab)
    assert saved is not None
    assert saved["check_image_id"] == NEW_ID


@pytest.mark.parametrize(
    ("break_it", "problem"),
    [
        ("forget", "No Runner inputs are remembered"),
        ("stale", f"must hold {NEW_ID}"),
        ("delete", "remembered images is missing"),
    ],
)
def test_problems_are_reported_before_anything_is_retired(
    world, monkeypatch, break_it, problem
):
    lab, args, events = world
    runner_memory.dispatch(lab, args)
    events.clear()
    if break_it == "forget":
        runner_memory.forget(lab)
    elif break_it == "stale":
        runner_vm.CHECK_PIN.write_text(f"check_image:\n  image_id: {NEW_ID}\n")
    else:
        args.images.unlink()
    (result,) = runner_memory.results(lab, CONFIG)
    assert not result.ok
    assert problem in result.detail
    stub_upgrade(monkeypatch, lab, events)
    with pytest.raises(RuntimeError, match=problem):
        lifecycle.apply(lab, Path("sandbox.yml"))
    assert not events
    assert not lab.pending.exists()


@pytest.mark.parametrize(
    "content",
    [
        "{not json",
        "[]",
        "{}",
        json.dumps(dict.fromkeys(runner_memory.FIELDS, "x") | {"disk": 1}),
    ],
)
def test_an_invalid_inputs_file_fails_cleanly(world, monkeypatch, content):
    lab, args, events = world
    runner_memory.dispatch(lab, args)
    events.clear()
    runner_memory.path(lab).write_text(content)
    (result,) = runner_memory.results(lab, CONFIG)
    assert (result.ok, result.service, result.subject) == (False, "runner", "inputs")
    assert "are invalid" in result.detail
    assert "runner create test" in str(result)
    stub_upgrade(monkeypatch, lab, events)
    with pytest.raises(RuntimeError, match="are invalid"):
        lifecycle.apply(lab, Path("sandbox.yml"))
    assert not events
    with pytest.raises(RuntimeError, match="runner create test"):
        runner_memory.restore(lab, CONFIG)

    monkeypatch.setattr(runner_vm, "dispatch", lambda *_a: None)
    runner_memory.dispatch(lab, argparse.Namespace(runner_action="destroy"))
    assert not runner_memory.path(lab).exists()


def test_preflight_fails_on_a_stale_archive(world, monkeypatch, capsys):
    lab, args, _events = world
    runner_memory.dispatch(lab, args)
    runner_vm.CHECK_PIN.write_text(f"check_image:\n  image_id: {NEW_ID}\n")
    monkeypatch.setattr(lifecycle, "sandbox_settings", lambda *_a: CONFIG)
    for name in ("host_results", "model_results", "hosted_tool_results"):
        monkeypatch.setattr(preflight, name, lambda *_a: [])
    with pytest.raises(SystemExit):
        preflight.run(lab, Path("sandbox.yml"))
    assert "FAIL runner inputs" in capsys.readouterr().out


def test_a_later_apply_brings_back_a_missing_runner(world):
    lab, args, events = world
    runner_memory.remember(lab, args)
    runner_memory.restore(lab, CONFIG)
    runner_memory.restore(lab, CONFIG)  # Already running: left alone.
    assert events == [("create", OLD_ID)]


def test_a_repository_that_opted_out_gets_no_runner(world):
    lab, args, events = world
    runner_memory.remember(lab, args)
    runner_memory.restore(lab, {})
    assert not events
    assert runner_memory.results(lab, {}) == []


def test_a_failed_recreate_says_what_to_run(world, monkeypatch):
    lab, args, _events = world
    runner_memory.remember(lab, args)

    def fail(*_args):
        raise RuntimeError("did not come online")

    monkeypatch.setattr(runner_vm, "create", fail)
    with pytest.raises(RuntimeError, match="runner create test"):
        runner_memory.restore(lab, CONFIG)


def test_destroying_the_sandbox_forgets_the_inputs(world, monkeypatch):
    lab, args, _events = world
    runner_memory.remember(lab, args)
    file = runner_memory.path(lab)
    monkeypatch.setattr(lab, "unpublish_access", lambda: None)
    monkeypatch.setattr(lab, "instance_status", lambda: None)
    lab.destroy()
    assert not file.exists()


def assert_refused(world, monkeypatch, problem):
    """preflight gets a FAIL row and apply stops before it retires anything."""
    lab, _args, events = world
    (result,) = runner_memory.results(lab, CONFIG)
    assert (result.ok, result.service, result.subject) == (False, "runner", "inputs")
    assert problem in result.detail
    events.clear()
    stub_upgrade(monkeypatch, lab, events)
    with pytest.raises(RuntimeError, match="was not removed"):
        lifecycle.apply(lab, Path("sandbox.yml"))
    assert not events


def bad_manifest(file: Path) -> None:
    info = tarfile.TarInfo("manifest.json")
    info.size = 3
    with tarfile.open(file, "w") as bundle:
        bundle.addfile(info, io.BytesIO(b"[1]"))


@pytest.mark.parametrize(
    ("break_it", "problem"),
    [
        (lambda args: args.images.write_bytes(b"not a tar"), "opened successfully"),
        (lambda args: args.images.write_bytes(b""), "empty"),
        (lambda args: bad_manifest(args.images), "not a docker save archive"),
        (lambda args: Path(f"{args.disk}.sha256").write_text(""), "out of range"),
    ],
)
def test_damaged_files_are_refused(world, monkeypatch, break_it, problem):
    lab, args, _events = world
    runner_memory.dispatch(lab, args)
    break_it(args)
    assert_refused(world, monkeypatch, problem)


def test_a_malformed_base_image_id_is_refused(world, monkeypatch):
    lab, args, _events = world
    runner_memory.dispatch(lab, args)
    saved = runner_memory.path(lab)
    saved.write_text(saved.read_text().replace(BASE_ID, "sha256:xyz"))
    assert_refused(world, monkeypatch, "full runner base image ID")


@pytest.mark.parametrize("remembered", [True, False])
@pytest.mark.parametrize("content", ["{not json", "{}", "[]"])
def test_a_damaged_runner_record_is_refused(world, monkeypatch, content, remembered):
    lab, args, _events = world
    runner_memory.dispatch(lab, args)
    if not remembered:
        runner_memory.forget(lab)
    (runner_vm.directory(lab) / "environment.json").write_text(content)
    assert_refused(world, monkeypatch, "Runner VM record")


@pytest.mark.parametrize(
    ("content", "problem"),
    [
        ("{not json", "Expecting property name"),
        ("[]", "repository record"),
        ("null", "repository record"),
        ('"ready"', "repository record"),
    ],
)
def test_a_damaged_repository_record_is_refused(world, monkeypatch, content, problem):
    lab, args, _events = world
    runner_memory.dispatch(lab, args)
    (lab.repository_state / "demo.json").write_text(content)
    assert_refused(world, monkeypatch, problem)


@pytest.mark.parametrize(
    "error",
    [OSError("no systemctl"), subprocess.CalledProcessError(1, "systemctl")],
)
def test_an_unknown_vm_state_says_what_to_run(world, monkeypatch, error):
    lab, args, events = world
    runner_memory.dispatch(lab, args)
    events.clear()

    def fail(*_args):
        raise error

    monkeypatch.setattr(testenv, "service_state", fail)
    with pytest.raises(RuntimeError, match="runner create test"):
        runner_memory.restore(lab, CONFIG)
    assert not events


def test_a_failed_destroy_keeps_the_inputs(world, monkeypatch):
    lab, args, _events = world
    runner_memory.dispatch(lab, args)

    def fail(*_args):
        raise RuntimeError("could not stop")

    monkeypatch.setattr(runner_vm, "dispatch", fail)
    with pytest.raises(RuntimeError, match="could not stop"):
        runner_memory.dispatch(lab, argparse.Namespace(runner_action="destroy"))
    assert runner_memory.load(lab) is not None


def test_a_destroy_that_fails_after_removal_stays_destroyed(world, monkeypatch):
    lab, args, events = world
    runner_memory.dispatch(lab, args)

    def remove_then_fail(_lab, _args):
        runner_vm.destroy(_lab, runner_vm.directory(_lab), withdraw=False)
        raise RuntimeError("unregister failed")

    monkeypatch.setattr(runner_vm, "dispatch", remove_then_fail)
    with pytest.raises(RuntimeError, match="unregister failed"):
        runner_memory.dispatch(lab, argparse.Namespace(runner_action="destroy"))
    assert runner_memory.load(lab) is None
    events.clear()
    stub_upgrade(monkeypatch, lab, events)
    lifecycle.apply(lab, Path("sandbox.yml"))
    assert events == ["snapshot", "activate"]
    assert not runner_vm.exists(lab)


@pytest.mark.parametrize("through", ["create", "apply"])
def test_unsaved_inputs_only_warn(world, monkeypatch, capsys, through):
    lab, args, events = world
    if through == "apply":
        runner_memory.remember(lab, args)

    def fail(*_args):
        raise OSError("disk full")

    monkeypatch.setattr(runner_memory, "remember", fail)
    if through == "create":
        monkeypatch.setattr(runner_vm, "dispatch", runner_vm.create)
        runner_memory.dispatch(lab, args)
    else:
        runner_memory.restore(lab, CONFIG)
    assert len(events) == 1
    assert "weren't saved: disk full" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("changes", "problem"),
    [
        ({"format": "raw"}, "standalone sealed Campo qcow2"),
        ({"backing-filename": "base.qcow2"}, "standalone sealed Campo qcow2"),
        ({"virtual-size": runner_vm.DISK_MAX_GIB * 2**30 + 1}, "at most"),
    ],
)
def test_a_disk_that_create_would_reject_is_refused(
    world, monkeypatch, changes, problem
):
    lab, args, _events = world
    runner_memory.dispatch(lab, args)
    stub_qemu_img(monkeypatch, changes)
    assert_refused(world, monkeypatch, problem)


@pytest.mark.parametrize(
    "error",
    [
        FileNotFoundError("No such file or directory: 'qemu-img'"),
        subprocess.CalledProcessError(1, "qemu-img"),
        subprocess.TimeoutExpired("qemu-img", 180),
    ],
)
def test_an_unusable_qemu_img_is_refused(world, monkeypatch, error):
    lab, args, _events = world
    runner_memory.dispatch(lab, args)

    def fail(*_args, **_kwargs):
        raise error

    monkeypatch.setattr(subprocess, "run", fail)
    assert_refused(world, monkeypatch, "qemu-img")


@pytest.mark.parametrize(
    "output",
    [
        "[]",
        "null",
        '{"format": "qcow2"}',
        '{"format": "qcow2", "virtual-size": null}',
        '{"format": "qcow2", "virtual-size": true}',
        '{"format": "qcow2", "virtual-size": -1}',
        '{"format": null, "virtual-size": 1}',
    ],
)
def test_unexpected_qemu_img_output_is_refused(world, monkeypatch, output):
    lab, args, _events = world
    runner_memory.dispatch(lab, args)
    done = subprocess.CompletedProcess([], 0, stdout=output)
    monkeypatch.setattr(subprocess, "run", lambda *_a, **_k: done)
    assert_refused(world, monkeypatch, "unexpected output")
