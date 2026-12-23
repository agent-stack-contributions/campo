"""Exercise upgrade locks and replacement of both private token files."""

import hashlib
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock

import pytest

from control_plane.sandbox import (
    capacity,
    dashboard_lease,
    install_time,
    settings,
    team,
)


@pytest.fixture
def saved_dashboard(tmp_path):
    project = tmp_path / "paperclip"
    settings.atomic_json(
        project / "site.compose.yaml", {"services": {"slot-11001-dashboard": {}}}
    )
    return project


def test_upgrade_rotates_once_and_repairs_split_pair(
    tmp_path, monkeypatch, saved_dashboard
):
    root = tmp_path / "team"
    settings.atomic_json(root / team.REGISTRY, [team.slot_entry((11001, 18642, 18643))])
    key = root / "secrets/dashboard-11001"
    copy = key.with_suffix(".dashboard")
    dashboard_lease.rotate(key)
    stop = Mock()
    monkeypatch.setattr(dashboard_lease, "compose", stop)

    def fingerprint(path):
        return hashlib.sha256(path.read_bytes()).digest()

    before = fingerprint(key)
    with dashboard_lease.maintenance(tmp_path, tmp_path):
        stop.assert_called_once_with(tmp_path, 11001, "rm", "-f", "-s")
        after = fingerprint(key)
        assert before != after == fingerprint(copy)
        assert key.stat().st_mode & 0o777 == 0o600
        assert copy.stat().st_mode & 0o777 == 0o444
    with dashboard_lease.maintenance(tmp_path, tmp_path):
        assert fingerprint(key) == after
        assert stop.call_args_list[-1].args == (tmp_path, 11001, "rm", "-f", "-s")
    with dashboard_lease.maintenance(tmp_path, tmp_path, upgrade=False):
        assert fingerprint(key) == after
        assert stop.call_args_list[-1].args == (tmp_path, 11001, "rm", "-f", "-s")
    settings.atomic_text(key, "interrupted")
    with dashboard_lease.maintenance(tmp_path, tmp_path):
        assert after != fingerprint(key) == fingerprint(copy)


def test_upgrade_excludes_other_deployments(tmp_path):
    def try_hire():
        with team.deployment_lock(tmp_path, blocking=False):
            return True

    with ThreadPoolExecutor(max_workers=1) as pool:
        with dashboard_lease.maintenance(tmp_path, tmp_path):
            with pytest.raises(BlockingIOError):
                pool.submit(try_hire).result()
        assert pool.submit(try_hire).result()


@pytest.mark.parametrize("missing", ["key", "copy", "both"])
def test_upgrade_repairs_missing_files_once_per_slot(
    tmp_path, monkeypatch, missing, saved_dashboard
):
    root = tmp_path / "team"
    entry = team.slot_entry((11001, 18642, 18643))
    settings.atomic_json(root / team.POLICY, {"slots": [entry]})
    settings.atomic_json(root / team.REGISTRY, [entry])
    (root / "dashboard-tokens-rotated").touch()
    key = root / "secrets/dashboard-11001"
    copy = key.with_suffix(".dashboard")
    if missing != "both":
        dashboard_lease.rotate(key)
        (key if missing == "key" else copy).unlink()
    remove = Mock()
    monkeypatch.setattr(dashboard_lease, "compose", remove)
    with dashboard_lease.maintenance(tmp_path, tmp_path):
        remove.assert_called_once_with(tmp_path, 11001, "rm", "-f", "-s")
        assert (
            hashlib.sha256(key.read_bytes()).digest()
            == hashlib.sha256(copy.read_bytes()).digest()
        )


def test_upgrade_removes_only_deployed_dashboards(
    tmp_path, monkeypatch, saved_dashboard
):
    slots = [(11001, 18642, 18643), (11002, 18644, 18645)]
    settings.atomic_json(
        tmp_path / "team" / team.REGISTRY, [team.slot_entry(slot) for slot in slots]
    )
    settings.atomic_json(
        tmp_path / "paperclip.compose.json",
        {"services": {f"slot-{uid}-dashboard": {} for uid, _, _ in slots}},
    )
    run = Mock()
    monkeypatch.setattr(subprocess, "run", run)
    with dashboard_lease.maintenance(tmp_path, tmp_path):
        run.assert_called_once_with(
            [
                *capacity.compose_command(saved_dashboard),
                "rm",
                "-f",
                "-s",
                "slot-11001-dashboard",
            ],
            cwd=saved_dashboard,
            check=True,
            stdout=sys.stderr,
            timeout=install_time.current().dashboard + install_time.OVERHEAD,
        )
        assert (tmp_path / "team/secrets/dashboard-11002.dashboard").is_file()
        assert (tmp_path / "team/dashboard-tokens-rotated").is_file()


def test_upgrade_retries_all_slots_after_removal_timeout(
    tmp_path, monkeypatch, saved_dashboard
):
    root = tmp_path / "team"
    slots = [(11001, 18642, 18643), (11002, 18644, 18645)]
    settings.atomic_json(
        root / team.REGISTRY, [team.slot_entry(slot) for slot in slots]
    )
    settings.atomic_json(
        saved_dashboard / "site.compose.yaml",
        {"services": {f"slot-{uid}-dashboard": {} for uid, _, _ in slots}},
    )
    remove = Mock(
        side_effect=[None, subprocess.TimeoutExpired("compose", 1), None, None]
    )
    monkeypatch.setattr(dashboard_lease, "compose", remove)
    marker = root / "dashboard-tokens-rotated"
    with (
        pytest.raises(subprocess.TimeoutExpired),
        dashboard_lease.maintenance(tmp_path, tmp_path),
    ):
        pytest.fail("Deployment must not start after a removal timeout")
    assert not marker.exists()
    first = root / "secrets/dashboard-11001"
    before = hashlib.sha256(first.read_bytes()).digest()
    with dashboard_lease.maintenance(tmp_path, tmp_path):
        assert marker.is_file()
        assert before != hashlib.sha256(first.read_bytes()).digest()
        assert [call.args[1] for call in remove.call_args_list] == [
            11001,
            11002,
            11001,
            11002,
        ]
