"""Check worker limits through sandbox YAML, apply and later hires."""

import json
from pathlib import Path

import pytest

from control_plane.sandbox import settings, team, worker_limits

ROOT = Path(__file__).resolve().parents[1]
BASE = ROOT / "components/agent-runtime/hermes/hire/profile.compose.yml"


@pytest.mark.parametrize(
    "value",
    [
        {"unknown": 1},
        {"pids_limit": True},
        {"pids_limit": -1},
        {"mem_limit_mib": "1g"},
        {"mem_reservation_mib": 0},
        {"mem_limit_mib": 1024, "mem_reservation_mib": 1025},
        {"mem_limit_mib": 511},
        {"pids_limit": 127},
    ],
)
def test_invalid_limits(value):
    with pytest.raises(ValueError, match="worker_limits"):
        worker_limits.parse({"worker_limits": value}, managed=True)


def test_minimum_limits():
    values = {"mem_limit_mib": 512, "pids_limit": 128}
    assert worker_limits.parse({"worker_limits": values}, managed=True) == {
        "worker_limits": values
    }
    assert worker_limits.compose({worker_limits.EXTENSION: values}) == {
        "mem_limit": "512m",
        "memswap_limit": "512m",
        "pids_limit": 128,
    }


def test_existing_workers_and_later_hires(tmp_path):
    config = tmp_path / "sandbox.yml"
    config.write_text(
        (ROOT / "examples/sandbox/local-model.yml").read_text()
        + "\nworker_limits: {mem_limit_mib: 2048, mem_reservation_mib: 1228, pids_limit: 768}\n"
    )
    desired = settings.load(config, default_revision=lambda: "a" * 40)
    request = settings.applied(desired)
    assert request["worker_limits"] == desired["worker_limits"]
    directory = tmp_path / "team"
    (directory / "secrets").mkdir(parents=True)
    path = tmp_path / "paperclip.compose.json"
    path.write_text(json.dumps({"services": {}, "volumes": {}}))
    worker_limits.reconcile(tmp_path, request)
    overlay = json.loads(path.read_text())
    slot = (11001, 18642, 18643)
    team.register_services(overlay, BASE, directory, slot)
    worker = overlay["services"]["slot-11001"]
    assert worker["mem_limit"] == worker["memswap_limit"] == "2048m"
    assert worker["mem_reservation"] == "1228m"
    assert worker["pids_limit"] == 768
    assert (
        not worker_limits.compose(overlay).keys()
        & overlay["services"]["slot-11001-store"].keys()
    )
    dashboard = overlay["services"]["slot-11001-dashboard"]
    assert dashboard["mem_limit"] == "512m"
    assert dashboard["pids_limit"] == 256
    (directory / team.REGISTRY).write_text(json.dumps([team.slot_entry(slot)]))
    path.write_text(json.dumps(overlay))
    assert not worker_limits.reconcile(tmp_path, request, retry=True)
    assert worker_limits.reconcile(tmp_path, {}, retry=True)
    assert worker_limits.reconcile(tmp_path, {}, retry=True)
    updated = json.loads(path.read_text())
    assert worker_limits.EXTENSION not in updated
    assert "mem_reservation" not in updated["services"]["slot-11001"]
    assert worker_limits.compose({}) == {
        "mem_limit": "1536m",
        "memswap_limit": "1536m",
        "pids_limit": 512,
    }
    assert (
        worker_limits.compose({}).items() <= updated["services"]["slot-11001"].items()
    )


def test_missing_worker_service(tmp_path):
    directory = tmp_path / "team"
    directory.mkdir()
    slot = (11001, 18642, 18643)
    (directory / team.REGISTRY).write_text(json.dumps([team.slot_entry(slot)]))
    path = tmp_path / "paperclip.compose.json"
    path.write_text(json.dumps({"services": {}}))
    assert not worker_limits.reconcile(tmp_path, {}, retry=True)
    assert json.loads(path.read_text())["services"] == {}
