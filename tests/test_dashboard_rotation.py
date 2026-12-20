"""Exercise upgrade locks and replacement of both private token files."""

import fcntl
import hashlib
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
        stop.assert_called_once_with(tmp_path, 11001, "stop")
        after = fingerprint(key)
        assert before != after == fingerprint(copy)
        assert key.stat().st_mode & 0o777 == 0o600
        assert copy.stat().st_mode & 0o777 == 0o444
    with dashboard_lease.maintenance(tmp_path, tmp_path):
        assert fingerprint(key) == after
    settings.atomic_text(key, "interrupted")
    with dashboard_lease.maintenance(tmp_path, tmp_path):
        assert after != fingerprint(key) == fingerprint(copy)


def test_upgrade_refuses_busy_dashboard(tmp_path):
    with (tmp_path / "lease").open("a") as reader:
        fcntl.flock(reader, fcntl.LOCK_SH)
        with (
            pytest.raises(RuntimeError, match="busy"),
            dashboard_lease.exclusive(tmp_path, 0),
        ):
            pytest.fail("overlapped an active admin call")
