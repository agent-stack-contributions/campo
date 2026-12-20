"""Exercise slot locks and the socket lifetime without a Docker daemon."""

import os
import socket
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import Mock

import pytest

from control_plane.sandbox import approvals, dashboard_lease, settings, team


def test_stop_never_interrupts_reader_or_grace(tmp_path, monkeypatch):
    (tmp_path / "team").mkdir()
    run = Mock()
    monkeypatch.setattr(dashboard_lease, "compose", run)
    path = dashboard_lease.directory(tmp_path, 11001) / "lease"
    with dashboard_lease.held(tmp_path, tmp_path, 11001):
        assert "--wait" in run.call_args.args
        run.reset_mock()
        os.utime(path, (0, 0))
        dashboard_lease.stop_idle(tmp_path, tmp_path, 11001)
        run.assert_not_called()
    dashboard_lease.stop_idle(tmp_path, tmp_path, 11001)
    run.assert_not_called()
    os.utime(path, (0, 0))
    dashboard_lease.stop_idle(tmp_path, tmp_path, 11001)
    run.assert_called_once_with(tmp_path, 11001, "stop")


@pytest.mark.parametrize("mode", ["manual", "smart"])
def test_approval_dashboard_stays_up(tmp_path, monkeypatch, mode):
    approvals.save(tmp_path, mode)
    (tmp_path / "team").mkdir()
    run = Mock()
    monkeypatch.setattr(dashboard_lease, "compose", run)
    monkeypatch.setattr(dashboard_lease, "GRACE", 0)
    dashboard_lease.stop_idle(tmp_path, tmp_path, 11001)
    run.assert_not_called()
    config = team.dashboard_settings(mode)
    assert "profiles" not in config
    assert config["restart"] == "unless-stopped"


def test_client_holds_connection_until_exit(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    # Relative paths fit the Unix socket limit even in a deep checkout.
    root = type(tmp_path)(".")
    (root / "team").mkdir()
    with socket.socket(socket.AF_UNIX) as server, ThreadPoolExecutor() as pool:
        server.bind(str(root / "team" / team.CAPACITY_SOCKET))
        server.listen()
        server.settimeout(3)

        def accept():
            with server.accept()[0] as peer:
                peer.settimeout(3)
                assert peer.recv(24) == b"admin 18643\n"
                peer.sendall(b"ready\n")
                assert peer.recv(1) == b""

        future = pool.submit(accept)
        with dashboard_lease.client(root, 18643):
            assert not future.done()
        future.result(timeout=3)


def test_unregistered_port_is_refused(tmp_path):
    settings.atomic_json(
        tmp_path / "team" / team.REGISTRY, [team.slot_entry((11001, 18642, 18643))]
    )
    with pytest.raises(ValueError, match="Unknown Dashboard"):
        dashboard_lease.serve(tmp_path, tmp_path, 18642)
