"""Doctor finds the Runner VM from its recorded setup, not an env var."""

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from control_plane.sandbox import (
    doctor,
    doctor_runner,
    runner_doctor,
    runner_vm,
    testenv,
)

IMAGE = "sha256:abc"
OTHER = "sha256:other"


def pin(root: Path, image_id: str = IMAGE) -> None:
    (root / "config/catalog").mkdir(parents=True, exist_ok=True)
    (root / doctor.CHECK_IMAGE_PIN).write_text(
        f"check_image:\n  image_id: {image_id}\n  tree: unbuilt\n"
    )


def record(image_id: str | None = IMAGE) -> dict[str, Any]:
    return {
        "images": {"campo-offline": image_id, "campo-lan": OTHER},
        "tags": {"campo-offline": "campo-check:pinned"},
    }


@pytest.fixture(autouse=True)
def no_runner_env(monkeypatch):
    monkeypatch.delenv("CAMPO_RUNNER_DOCKER_HOST", raising=False)


def test_healthy_recorded_setup_passes_without_the_env_var(tmp_path):
    pin(tmp_path)
    inspected: list[str] = []
    (result,) = doctor.check_image_results(
        tmp_path, inspected.append, runner_record=record(), runner_running=True
    )
    assert result.ok
    assert not result.skipped
    assert IMAGE in result.detail
    assert inspected == []  # no probe of the sandbox's Docker host


def test_missing_image_in_recorded_setup_fails_without_the_env_var(tmp_path):
    pin(tmp_path)
    (result,) = doctor.check_image_results(tmp_path, runner_record=record(OTHER))
    assert not result.ok
    assert not result.skipped
    assert OTHER in result.detail
    assert IMAGE in result.detail
    assert "runner create" in result.fix


def test_recorded_setup_without_a_check_image_fails(tmp_path):
    pin(tmp_path)
    (result,) = doctor.check_image_results(tmp_path, runner_record={"images": {}})
    assert not result.ok
    assert "runner create" in result.fix


@pytest.mark.parametrize("recorded_image", [IMAGE, OTHER])
def test_stopped_runner_vm_skips_image_check(tmp_path, recorded_image):
    pin(tmp_path)
    (result,) = doctor.check_image_results(
        tmp_path, runner_record=record(recorded_image), runner_running=False
    )
    assert result.ok
    assert result.skipped
    assert str(result).startswith("SKIP check-environment check image")
    assert "not running" in result.detail


def test_explicit_docker_host_still_probes_instead_of_the_record(tmp_path):
    pin(tmp_path)
    inspected: list[str] = []
    (result,) = doctor.check_image_results(
        tmp_path,
        inspected.append,
        docker_host="tcp://runner-host:2376",
        runner_record=record(OTHER),
    )
    assert result.ok
    assert inspected == [IMAGE]


def test_no_host_and_no_record_still_skips(tmp_path):
    pin(tmp_path)
    (result,) = doctor.check_image_results(tmp_path)
    assert result.ok
    assert result.skipped


def test_recorded_runner_host_is_separate_from_workers():
    (result,) = doctor.docker_host_results(
        None, "unix:///var/run/docker.sock", recorded=True
    )
    assert result.ok
    assert not result.skipped
    assert "Runner VM" in result.detail


def fake_lab(tmp_path: Path) -> Any:
    state = tmp_path / "campo-work.json"
    return SimpleNamespace(state=state, read=lambda: {"instance_id": "abc123"})


def test_recorded_setup_reads_environment_json(tmp_path):
    lab = fake_lab(tmp_path)
    target = runner_vm.directory(lab)
    target.mkdir()
    (target / "environment.json").write_text(
        json.dumps({"role": "runner", "images": {"campo-offline": IMAGE}})
    )
    setup = runner_doctor.recorded_setup(lab)
    assert setup is not None
    assert setup["images"] == {"campo-offline": IMAGE}


@pytest.mark.parametrize("value", [None, {"role": "test"}, "not json"])
def test_recorded_setup_is_none_without_a_runner_record(tmp_path, value):
    lab = fake_lab(tmp_path)
    if value is not None:
        target = runner_vm.directory(lab)
        target.mkdir()
        (target / "environment.json").write_text(
            value if isinstance(value, str) else json.dumps(value)
        )
    assert runner_doctor.recorded_setup(lab) is None


def test_doctor_request_forwards_images_and_running(tmp_path, monkeypatch):
    lab = fake_lab(tmp_path)
    target = runner_vm.directory(lab)
    target.mkdir()
    (target / "environment.json").write_text(
        json.dumps({"role": "runner", "images": {"campo-offline": IMAGE}, "tags": {}})
    )
    monkeypatch.setattr(testenv, "service_state", lambda *_a, **_k: "active")
    request = runner_doctor.doctor_request(lab)
    assert request is not None
    assert request["running"] is True
    assert request["record"]["images"]["campo-offline"] == IMAGE


def test_doctor_request_is_none_without_a_record(tmp_path):
    assert runner_doctor.doctor_request(fake_lab(tmp_path)) is None


def test_pinned_image_reads_the_pin(tmp_path):
    pin(tmp_path)
    assert doctor_runner.pinned_image(tmp_path) == IMAGE
    assert doctor_runner.pinned_image(tmp_path / "empty") is None


def test_instance_doctor_forwards_the_recorded_runner_setup(monkeypatch):
    from control_plane.sandbox import instance

    sent = []

    class Lab:
        def instance_status(self):
            return "Running"

        def read(self):
            return {}

        def source(self, config):
            return "/src"

        def supports_doctor(self, source):
            return True

        def _show_recovery(self, source, config):
            return None

        def guest(self, *args, **kwargs):
            sent.append(kwargs.get("data"))
            return b""

    monkeypatch.setattr(
        runner_doctor,
        "doctor_request",
        lambda lab: {"record": {"images": {"campo-offline": IMAGE}}, "running": True},
    )
    instance.Sandbox.doctor(Lab())  # type: ignore[arg-type]
    payload = sent[-1]
    assert payload is not None
    assert json.loads(payload)["runner"]["running"] is True
    assert json.loads(payload)["runner"]["record"]["images"]["campo-offline"] == IMAGE


def test_unknown_runner_state_skips_instead_of_passing(tmp_path):
    pin(tmp_path)
    (result,) = doctor.check_image_results(
        tmp_path, runner_record=record(), runner_running=None
    )
    assert result.ok
    assert result.skipped
    assert "could not be read" in result.detail


def test_mismatched_record_fails_even_when_runner_state_is_unknown(tmp_path):
    pin(tmp_path)
    (result,) = doctor.check_image_results(
        tmp_path, runner_record=record(OTHER), runner_running=None
    )
    assert not result.ok
    assert not result.skipped


def test_record_left_by_a_failed_create_does_not_pass(tmp_path, monkeypatch):
    # environment.json is written before start_qemu, so a create that
    # then fails leaves a matching record for a never-booted VM.
    pin(tmp_path)
    lab = fake_lab(tmp_path)
    target = runner_vm.directory(lab)
    target.mkdir()
    (target / "environment.json").write_text(
        json.dumps({"role": "runner", "images": {"campo-offline": IMAGE}})
    )

    def unreadable(*_a, **_k):
        raise OSError("unit unreadable")

    monkeypatch.setattr(testenv, "service_state", unreadable)
    request = runner_doctor.doctor_request(lab)
    assert request is not None
    assert request["running"] is None
    (result,) = doctor.check_image_results(
        tmp_path,
        runner_record=request["record"],
        runner_running=request["running"],
    )
    assert not (result.ok and not result.skipped)


def test_explicit_host_equal_to_workers_fails_even_with_a_recorded_setup():
    (result,) = doctor.docker_host_results(
        "tcp://h:2376", "tcp://h:2376", recorded=True
    )
    assert not result.ok
    assert not result.skipped
    assert "share the Docker host" in result.detail


def test_explicit_separate_host_passes_with_a_recorded_setup():
    (result,) = doctor.docker_host_results(
        "tcp://runner-host:2376", "unix:///var/run/docker.sock", recorded=True
    )
    assert result.ok
    assert not result.skipped
    assert "separate from workers" in result.detail


def test_doctor_request_running_is_none_when_the_unit_cannot_be_read(
    tmp_path, monkeypatch
):
    lab = fake_lab(tmp_path)
    target = runner_vm.directory(lab)
    target.mkdir()
    (target / "environment.json").write_text(
        json.dumps({"role": "runner", "images": {"campo-offline": IMAGE}, "tags": {}})
    )

    def unreadable(*_a, **_k):
        raise OSError("unit unreadable")

    monkeypatch.setattr(testenv, "service_state", unreadable)
    request = runner_doctor.doctor_request(lab)
    assert request is not None
    assert request["running"] is None
