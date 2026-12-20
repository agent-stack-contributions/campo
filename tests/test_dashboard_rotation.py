"""Exercise upgrade locks and replacement of both private token files."""

import hashlib
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock

import pytest

from control_plane.sandbox import dashboard_lease, settings, team


def test_upgrade_rotates_once_and_repairs_split_pair(tmp_path, monkeypatch):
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
def test_upgrade_repairs_missing_files_once_per_slot(tmp_path, monkeypatch, missing):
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
