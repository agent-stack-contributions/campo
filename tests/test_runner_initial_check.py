"""Check that a new Runner VM starts the first check on main."""

import argparse
from typing import Any, cast

from control_plane.sandbox import actions, runner_vm, settings, testenv

CHECK_ID = "sha256:" + "c" * 64
BASE_ID = "sha256:" + "b" * 64
TAGS = {"campo-offline": "campo-check:pinned", "campo-lan": "campo-runner-base:pinned"}
RUNNERS = [
    {"label": label, "id": index, "uuid": f"uuid-{label}", "token": f"reg-{label}"}
    for index, label in enumerate(actions.LABELS, 1)
]


class ExistingFile:
    """A stand-in for `Path` that reports every path as an existing file.

    The guest image ships `/usr/bin/nc`, but the host running the tests may not.
    """

    def __init__(self, _value):
        pass

    def is_file(self):
        return True


def test_the_initial_check_is_dispatched_after_the_runner_is_ready(
    monkeypatch, tmp_path
):
    """A freshly imported main gets a check with no push, once the lanes are up."""
    order = []

    def record(name):
        def inner(*_args, **_kwargs):
            order.append(name)

        return inner

    class Lab:
        state = tmp_path / "campo-test.yaml"

        def instance_status(self):
            return "Running"

        def read(self):
            return {
                "instance_id": "abc",
                "ports": {"forgejo": 3000},
                "actions": {"repositories": ["demo"]},
            }

    images = tmp_path / "images.tar"
    images.write_bytes(b"x")
    disk = tmp_path / "disk.qcow2"
    disk.write_bytes(b"x")
    binary = tmp_path / "forgejo-runner"
    binary.write_bytes(b"x")

    monkeypatch.setattr(testenv, "require_kvm", lambda _what: None)
    monkeypatch.setattr(runner_vm, "Path", ExistingFile)
    monkeypatch.setattr(
        runner_vm, "runner_pin", lambda: {"version": "v1", "sha256": "0" * 64}
    )
    monkeypatch.setattr(runner_vm, "check_image_id", lambda value: value)
    monkeypatch.setattr(runner_vm, "payload", lambda *a, **k: None)
    monkeypatch.setattr(runner_vm, "image_tags", lambda *a, **k: TAGS)
    monkeypatch.setattr(testenv, "prepare_disk", lambda *a, **k: "disk")
    monkeypatch.setattr(runner_vm, "operation", lambda *a, **k: "op")

    def enroll(_lab, request):
        order.append(request["action"])
        return {"runners": RUNNERS}

    monkeypatch.setattr(runner_vm, "enroll", enroll)
    monkeypatch.setattr(runner_vm, "seed_config", lambda *a, **k: {})
    monkeypatch.setattr(testenv, "write_seed", lambda *a, **k: None)
    monkeypatch.setattr(settings, "atomic_json", lambda *a, **k: None)
    monkeypatch.setattr(testenv, "start_qemu", lambda *a, **k: None)
    monkeypatch.setattr(runner_vm, "wait_ready", record("wait"))
    monkeypatch.setattr(runner_vm, "trigger_initial_check", record("dispatch"))
    args = argparse.Namespace(
        repository="demo",
        check_image_id=CHECK_ID,
        base_image_id=BASE_ID,
        images=images,
        runner_binary=binary,
        disk=disk,
    )
    runner_vm.create(cast(Any, Lab()), args)
    assert order == ["enroll", "wait", "dispatch"]


def test_a_refused_dispatch_does_not_stop_the_runner(monkeypatch, capsys):
    """The initial check is best-effort: a refusal leaves the runner usable."""

    def refuse(_lab, _request):
        raise RuntimeError("dispatch refused")

    monkeypatch.setattr(runner_vm, "enroll", refuse)
    runner_vm.trigger_initial_check(cast(Any, object()), {"action": "enroll"})
    assert "Could not start the initial check on main" in capsys.readouterr().err
