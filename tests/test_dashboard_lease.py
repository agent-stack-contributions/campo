"""Exercise slot locks and the socket lifetime without a Docker daemon."""

import json
import os
import socket
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock, call

import pytest

from control_plane.sandbox import (
    approvals,
    capacity,
    dashboard_lease,
    experiments,
    install,
    settings,
    team,
    worker_runtime,
)
from tests.slot_docker_fixture import SlotDocker


def test_stop_never_interrupts_reader_or_grace(tmp_path, monkeypatch):
    (tmp_path / "team").mkdir()
    run = Mock()
    monkeypatch.setattr(dashboard_lease, "compose", run)
    monkeypatch.setattr(worker_runtime, "ensure_locked", Mock())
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
    config = dashboard_lease.dashboard_settings(mode)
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


def test_one_waiter_tracks_the_last_release(tmp_path, monkeypatch):
    (tmp_path / "team").mkdir()
    run = Mock()
    monkeypatch.setattr(dashboard_lease, "compose", run)
    path = dashboard_lease.directory(tmp_path, 11001)
    clock = Mock()
    monkeypatch.setattr(dashboard_lease, "time", clock)
    clock.time.return_value = 1000
    lease = path / "lease"
    lease.touch()
    os.utime(lease, (1000, 1000))
    sleeps = []

    def sleep(seconds):
        sleeps.append(seconds)
        assert len(sleeps) <= 2
        if len(sleeps) == 1:
            # Another client left halfway through the original grace.
            os.utime(lease, (1060, 1060))
            dashboard_lease.stop_idle(tmp_path, tmp_path, 11001, wait=True)
            run.assert_not_called()
        clock.time.return_value += seconds

    clock.sleep.side_effect = sleep
    dashboard_lease.stop_idle(tmp_path, tmp_path, 11001, wait=True)
    assert sleeps == [120, 60]
    run.assert_called_once_with(tmp_path, 11001, "stop")


def test_sweep_continues_after_failed_stop(tmp_path, monkeypatch, capsys):
    slots = [(11001, 18642, 18643), (11002, 18644, 18645)]
    settings.atomic_json(
        tmp_path / "team" / team.REGISTRY, [team.slot_entry(s) for s in slots]
    )
    for uid, _, _ in slots:
        lease = dashboard_lease.directory(tmp_path, uid) / "lease"
        lease.touch()
        os.utime(lease, (0, 0))
    run = Mock(side_effect=[subprocess.CalledProcessError(1, "stop"), None])
    monkeypatch.setattr(dashboard_lease, "compose", run)
    assert dashboard_lease.sweep(tmp_path, tmp_path) == 1
    assert run.call_args_list == [call(tmp_path, uid, "stop") for uid, _, _ in slots]
    assert "slot-11001" in capsys.readouterr().err
    run.side_effect = None
    assert dashboard_lease.sweep(tmp_path, tmp_path) == 0


@pytest.mark.parametrize(
    ("mode", "existing", "restart"),
    [
        ("manual", True, True),
        ("smart", True, True),
        ("off", True, False),
        ("manual", False, False),
    ],
)
def test_failed_replacement(tmp_path, monkeypatch, mode, existing, restart):
    (tmp_path / "team").mkdir()
    run = Mock()
    monkeypatch.setattr(approvals, "mode", lambda _: mode)
    monkeypatch.setattr(dashboard_lease, "compose", run)
    with (
        pytest.raises(RuntimeError, match="deploy failed"),
        dashboard_lease.replacing(tmp_path, tmp_path, 11001, existing=existing),
    ):
        raise RuntimeError("deploy failed")
    expected = ["rm"] if existing else []
    if restart:
        expected.append("up")
    assert [item.args[2] for item in run.call_args_list] == expected
    if existing:
        assert run.call_args_list[0].args == (tmp_path, 11001, "rm", "-f", "-s")


def test_restart_timeout_preserves_deploy_failure(tmp_path, monkeypatch, capsys):
    (tmp_path / "team").mkdir()
    approvals.save(tmp_path, "manual")
    run = Mock(side_effect=[None, subprocess.TimeoutExpired("up", 10)])
    monkeypatch.setattr(dashboard_lease, "compose", run)
    failure = subprocess.CalledProcessError(1, "deploy")
    with (
        pytest.raises(subprocess.CalledProcessError) as caught,
        dashboard_lease.replacing(tmp_path, tmp_path, 11001, existing=True),
    ):
        raise failure
    assert caught.value is failure
    assert run.call_args_list[0].args == (tmp_path, 11001, "rm", "-f", "-s")
    assert "Could not restart Dashboard for slot-11001" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("mode", "module", "step"),
    [
        ("manual", dashboard_lease, "start_dashboard"),
        ("smart", dashboard_lease, "start_dashboard"),
        ("off", experiments, "ensure_worker_users"),
    ],
)
@pytest.mark.parametrize("existing", [False, True])
def test_failed_late_step_rolls_back_the_new_slot(  # noqa: PLR0913 -- fixtures and cases
    tmp_path, monkeypatch, mode, module, step, existing
):
    private = tmp_path / "private"
    (private / "team/secrets").mkdir(parents=True)
    site = tmp_path / "stack/paperclip/site.compose.yaml"
    site.parent.mkdir(parents=True)
    overlay = private / "paperclip.compose.json"
    for path in (site, overlay):
        services: dict[str, object] = {"slot-11001": {}} if existing else {}
        path.write_text(json.dumps({"services": services, "volumes": {}}))
    before = site.read_bytes(), overlay.read_bytes()
    install.save_inventory({}, private / "inventory.json")
    approvals.save(private, mode)
    docker = SlotDocker("slot-11001", "slot-11002")
    monkeypatch.setattr(subprocess, "run", docker)

    def fail(*_args):
        assert "slot-11001-dashboard" in json.loads(site.read_text())["services"]
        raise subprocess.CalledProcessError(1, "up")

    monkeypatch.setattr(module, step, fail)
    source = Path(__file__).resolve().parents[1]
    with pytest.raises(subprocess.CalledProcessError):
        capacity.deploy(private, tmp_path / "stack", source, (11001, 18642, 18643))
    # Neither Compose file may keep a slot that the registry never recorded.
    assert (site.read_bytes(), overlay.read_bytes()) == before
    # A new slot leaves no container behind, but an existing worker keeps running.
    kept = {"slot-11001", "slot-11002"} if existing else {"slot-11002"}
    assert set(docker.containers.values()) == kept


def test_apply_skips_missing_dashboard(tmp_path):
    approvals.save(tmp_path, "manual")
    settings.atomic_json(
        tmp_path / "team" / team.REGISTRY, [team.slot_entry((11001, 18642, 18643))]
    )
    settings.atomic_json(
        tmp_path / "paperclip.compose.json", {"services": {"slot-11001": {}}}
    )
    assert dashboard_lease.apply_services(tmp_path) == ["slot-11001"]


@pytest.mark.parametrize("wait", [False, True])
def test_stop_idle_exits_when_dashboard_service_removed(tmp_path, monkeypatch, wait):
    (tmp_path / "team").mkdir()
    site = tmp_path / "paperclip/site.compose.yaml"
    settings.atomic_json(site, {"services": {"slot-11002-dashboard": {}}})
    lease = dashboard_lease.directory(tmp_path, 11001) / "lease"
    lease.touch()
    os.utime(lease, (0, 0))
    run = Mock()
    monkeypatch.setattr(dashboard_lease, "compose", run)
    monkeypatch.setattr(dashboard_lease, "GRACE", 0)
    dashboard_lease.stop_idle(tmp_path, tmp_path, 11001, wait=wait)
    run.assert_not_called()


def test_sweep_units_passes_install_timeout(tmp_path, monkeypatch):
    from control_plane.sandbox import install_time

    monkeypatch.setenv(install_time.ENV, "2400")
    sweep, _timer = dashboard_lease.sweep_units(tmp_path, tmp_path, tmp_path)
    assert f"Environment={install_time.ENV}=2400" in sweep
