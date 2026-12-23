"""Exercise worker parking through apply and read-only checks."""

import json
import shutil
import subprocess
from pathlib import Path
from unittest.mock import Mock

import pytest

from control_plane.sandbox import (
    approvals,
    capacity,
    dashboard_lease,
    doctor,
    doctor_models,
    doctor_mounts,
    doctor_tools,
    doctor_worker,
    guest,
    install,
    settings,
    team,
    worker_files,
    worker_parking,
    worker_runtime,
)
from tests.test_sandbox_staffing import managed

ROOT = Path(__file__).resolve().parents[1]
SLOT = (11001, 18642, 18643)
NAME = "slot-11001"


def make_overlay(tmp_path, slots):
    settings.atomic_json(
        tmp_path / "team" / team.REGISTRY, [team.slot_entry(slot) for slot in slots]
    )
    (tmp_path / "paperclip.env").touch()
    data = team.compose(ROOT, tmp_path, "hermes:test", tmp_path)
    data["services"]["server"]["image"] = "paperclip:test"
    data["networks"]["gateways"] = {}
    path = tmp_path / "paperclip.compose.json"
    settings.atomic_json(path, data)
    worker_runtime.mark(tmp_path, SLOT[0], stopped=True)
    return path


@pytest.fixture
def overlay(tmp_path):
    return make_overlay(tmp_path, [SLOT])


@pytest.fixture
def mixed_overlay(tmp_path):
    return make_overlay(tmp_path, [SLOT, (11002, 18644, 18645)])


def test_mixed_workers(tmp_path, mixed_overlay):
    with dashboard_lease.maintenance(tmp_path, tmp_path, upgrade=False) as services:
        assert services == ["slot-11002"]
        data = json.loads(mixed_overlay.read_text())["services"]
        assert {
            name for name, spec in data.items() if spec.get("profiles") == ["parked"]
        } == {NAME, f"{NAME}-store"}
    worker_runtime.mark(tmp_path, SLOT[0], stopped=False)
    with dashboard_lease.maintenance(tmp_path, tmp_path, upgrade=False):
        data = json.loads(mixed_overlay.read_text())["services"]
        assert not [
            name for name, spec in data.items() if "parked" in spec.get("profiles", [])
        ]


def test_scoped_apply_then_upgrade(tmp_path, overlay, monkeypatch):
    monkeypatch.setattr(install, "PRIVATE", tmp_path)
    monkeypatch.setattr(install, "STATE", tmp_path)
    play = Mock()
    monkeypatch.setattr(install, "play", play)
    dashboard_lease.apply_slot_settings({}, tmp_path)
    play.assert_not_called()
    site = tmp_path / "paperclip/site.compose.yaml"
    assert site.read_bytes() == overlay.read_bytes()
    assert json.loads(site.read_text())["services"][NAME]["profiles"] == ["parked"]
    monkeypatch.setattr(dashboard_lease, "compose", Mock())
    with dashboard_lease.maintenance(tmp_path, tmp_path) as services:
        assert services == []
        assert json.loads(overlay.read_text())["services"][NAME]["profiles"] == [
            "parked"
        ]
    worker_runtime.mark(tmp_path, SLOT[0], stopped=False)
    with dashboard_lease.maintenance(tmp_path, tmp_path) as services:
        assert services == [NAME]
        assert "profiles" not in json.loads(overlay.read_text())["services"][NAME]


@pytest.mark.parametrize("mode", ["off", "manual", "smart"])
def test_clear_before_wake_and_retry(tmp_path, overlay, monkeypatch, mode):
    monkeypatch.setattr(install, "PRIVATE", tmp_path)
    monkeypatch.setattr(install, "STATE", tmp_path)
    policy = worker_parking.parse({}, 24, managed=True)["worker_parking"]
    worker_parking.refresh(tmp_path, policy=policy)
    conf = (
        {"agent_approvals": mode}
        if mode != "off"
        else {"worker_parking": {"enabled": False}}
    )
    request = worker_parking.parse(conf, 24, managed=True) | {"agent_approvals": mode}
    assert not request["worker_parking"]["enabled"]
    dashboard_lease.apply_services(tmp_path)
    site = tmp_path / "paperclip/site.compose.yaml"
    settings.atomic_text(site, overlay.read_text())

    def status(*_):
        assert approvals.mode(tmp_path) == "off"
        assert not worker_runtime.can_park(tmp_path, *SLOT[:2])
        for path in (site, overlay):
            assert "profiles" not in json.loads(path.read_text())["services"][NAME]
        return "exited"

    monkeypatch.setattr(worker_runtime, "worker_status", status)
    monkeypatch.setattr(dashboard_lease, "compose", Mock())
    start = Mock(side_effect=[RuntimeError(), None])
    monkeypatch.setattr(worker_runtime, "start", start)
    with pytest.raises(RuntimeError, match=NAME):
        guest.save_policies(request)
    assert worker_runtime.parked(tmp_path) == {SLOT[0]}
    assert approvals.mode(tmp_path) == "off"
    guest.save_policies(request)
    assert approvals.mode(tmp_path) == mode
    assert start.call_count == 2
    assert not worker_runtime.parked(tmp_path)


@pytest.mark.parametrize("mode", ["manual", "smart"])
def test_clear_during_interrupted_removal(tmp_path, mixed_overlay, monkeypatch, mode):
    dashboard_lease.apply_services(tmp_path)
    site = tmp_path / "paperclip/site.compose.yaml"
    settings.atomic_text(site, mixed_overlay.read_text())
    capacity.note_retiring(tmp_path, SLOT, "peer")
    status = Mock(return_value="running healthy")
    monkeypatch.setattr(worker_runtime, "worker_status", status)
    dashboard_lease.clear_profiles_and_wake(tmp_path, tmp_path)
    status.assert_not_called()
    for path in (site, mixed_overlay):
        assert "profiles" not in json.loads(path.read_text())["services"][NAME]
    approvals.save(tmp_path, mode)
    assert NAME in dashboard_lease.apply_services(tmp_path)
    assert not worker_runtime.parked(tmp_path)


def test_crashed_worker_does_not_block_its_repair(tmp_path, overlay, monkeypatch):
    """An apply may bring the image or limits that a crashed worker needs."""
    settings.atomic_text(tmp_path / "paperclip/site.compose.yaml", overlay.read_text())
    worker_runtime.mark(tmp_path, SLOT[0], stopped=False)
    monkeypatch.setattr(worker_runtime, "worker_status", Mock(return_value="exited"))
    start = Mock(side_effect=RuntimeError("still broken"))
    monkeypatch.setattr(worker_runtime, "start", start)
    dashboard_lease.clear_profiles_and_wake(tmp_path, tmp_path)
    start.assert_not_called()
    assert NAME in dashboard_lease.apply_services(tmp_path)


def test_settings_require_health_even_with_parking_off(tmp_path, overlay, monkeypatch):
    directory = tmp_path / "team"
    (directory / worker_runtime.STATE).unlink()
    settings.atomic_json(directory / worker_runtime.PARKING, {"enabled": False})
    monkeypatch.setattr(worker_runtime, "worker_status", lambda *_: "running unhealthy")
    with (
        pytest.raises(RuntimeError, match="slot-11001 is not healthy"),
        worker_runtime.worker_running(directory, managed("peer", "Peer")),
    ):
        pytest.fail("settings change started")


@pytest.mark.parametrize(
    "error",
    [subprocess.TimeoutExpired("ps", 1), subprocess.CalledProcessError(1, "ps")],
)
def test_doctor_status_failure(tmp_path, overlay, monkeypatch, error):
    monkeypatch.setattr(
        doctor_mounts, "read_inventory", lambda _: {"stack_components": {}}
    )
    monkeypatch.setattr(worker_runtime, "worker_status", Mock(side_effect=error))
    monkeypatch.setattr(worker_files, "probe", Mock(return_value=None))
    results = doctor_mounts.results(tmp_path) + worker_files.results(
        {"outputs": True}, tmp_path
    )
    assert {item.service for item in results if not item.ok} == {
        "worker mounts",
        "worker zone",
        "files outputs",
    }
    assert not any(item.skipped for item in results)
    assert (
        "FAIL files outputs as slot-11001: could not read worker status"
        in doctor.render(results)
    )
    assert "parked" not in doctor.render(results)


def test_doctor_does_not_wake(tmp_path, overlay, monkeypatch):
    directory = tmp_path / "team"
    monkeypatch.setattr(
        doctor_mounts, "read_inventory", lambda _: {"stack_components": {}}
    )
    monkeypatch.setattr(worker_runtime, "worker_status", lambda *_: "exited")
    probe = Mock(return_value=None)
    monkeypatch.setattr(worker_files, "probe", probe)
    agent = managed("peer", "Peer")
    results = doctor_mounts.results(tmp_path) + worker_files.results(
        {"outputs": True}, tmp_path
    )
    results.append(doctor_tools.worker_result(directory, agent, {}))
    results.append(
        doctor_models.model_result(
            directory, agent, {"default": {"name": "model"}}, {}, (None, None)
        )
    )
    probe.assert_called_once_with("hermes", install.PROFILE)
    assert all(item.ok for item in results)
    assert {item.service for item in results if item.skipped} == {
        "worker mounts",
        "worker zone",
        "files outputs",
        "hermes",
        "hosted-tools",
    }
    assert "PASS worker health slot-11001: parked" in doctor.render(results)
    assert "SKIP files outputs as slot-11001: parked; not checked" in doctor.render(
        results
    )
    data = json.loads(overlay.read_text())
    data["services"][NAME]["network_mode"] = "none"
    settings.atomic_json(overlay, data)
    assert not doctor_mounts.results(tmp_path)[-1].ok
    worker_runtime.mark(tmp_path, SLOT[0], stopped=False)
    probe.return_value = "stopped"
    assert not worker_files.results({"outputs": True}, tmp_path)[-1].ok


def test_readers_and_writers(tmp_path, overlay, monkeypatch):
    path = dashboard_lease.directory(tmp_path, SLOT[0])
    with (
        dashboard_lease.exclusive(path, 0),
        doctor_worker.checking(tmp_path, SLOT[0]) as reason,
    ):
        assert reason == "worker is being changed; run doctor again"
    lease = path / "lease"
    before = lease.stat().st_mtime_ns
    monkeypatch.setattr(worker_runtime, "worker_status", lambda *_: "running healthy")
    with doctor_worker.checking(tmp_path, SLOT[0]) as reason:
        assert not reason
        with pytest.raises(dashboard_lease.Busy), dashboard_lease.exclusive(path, 0):
            pytest.fail("park acquired the lock")
    assert before == lease.stat().st_mtime_ns
    with worker_runtime.worker_running(tmp_path / "team", managed("peer", "Peer")):
        assert not worker_runtime.parked(tmp_path)
        with pytest.raises(dashboard_lease.Busy), dashboard_lease.exclusive(path, 0):
            pytest.fail("park acquired the lock")


def test_compose_profiles(tmp_path, mixed_overlay):
    overlay = mixed_overlay
    standalone = shutil.which("docker-compose")
    docker = shutil.which("docker")
    if standalone:
        command = [standalone]
    elif docker:
        command = [docker, "compose"]
    else:
        pytest.skip("Docker Compose not installed")
    version = subprocess.run(  # noqa: S603 -- static local Compose fixture
        [*command, "version", "--short"], capture_output=True, text=True, check=False
    )
    pin = json.loads((ROOT / "qualification/ci/artifacts.json").read_text())[
        "compose_version"
    ]
    if version.stdout.strip().removeprefix("v") != pin:
        pytest.skip(f"Needs Docker Compose {pin}")

    def render(case, *args):
        result = subprocess.run(  # noqa: S603 -- static local Compose fixture
            [
                *command,
                "--env-file",
                str(tmp_path / "paperclip.env"),
                "-f",
                str(overlay),
                *args,
            ],
            capture_output=True,
            timeout=20,
            text=True,
            check=False,
        )

        print(f"Compose {pin} {case}: exit {result.returncode}: {result.stderr}")
        return result

    assert dashboard_lease.apply_services(tmp_path) == ["slot-11002"]
    render("one parked worker", "config", "--quiet").check_returncode()
    worker_runtime.mark(tmp_path, SLOT[0], stopped=False)
    render(
        "woken worker with profile",
        "--profile",
        "parked",
        "config",
        "--quiet",
        NAME + "-dashboard",
    ).check_returncode()
    approvals.save(tmp_path, "manual")
    dashboard_lease.apply_services(tmp_path)
    render(
        "manual approvals after clearing profile", "config", "--quiet"
    ).check_returncode()
    settings.atomic_json(
        overlay, dashboard_lease.render_profiles(overlay, [NAME], {NAME})
    )
    render("manual approvals with parked profile", "config", "--quiet")
