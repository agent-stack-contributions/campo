"""Exercise the snapshot restore path without starting a Lima VM."""

import json
import ssl
import subprocess
import time
from pathlib import Path
from unittest.mock import Mock

import pytest

from control_plane.sandbox import (
    cli,
    drain_guest,
    health,
    lifecycle,
    settings,
    upgrade,
    vm,
)

TAG = "campo-" + "a" * 32


@pytest.mark.parametrize(("count", "seconds"), [(3, 135), (21, 225), (60, 300)])
def test_restore_sizes_paperclip_wait(tmp_path, monkeypatch, count, seconds):
    lab = cli.Sandbox("limactl", tmp_path, "campo-test")
    guest = Mock(return_value=b"container-id\n" * count)
    monkeypatch.setattr(lab, "guest", guest)

    assert lab._restore_port_timeout() == seconds
    guest.assert_called_once_with(
        "docker",
        "ps",
        "--all",
        "--quiet",
        "--filter",
        drain_guest.PROJECT,
        capture=True,
        timeout=drain_guest.DOCKER_SECONDS,
    )


def test_failed_container_start_leaves_marker_for_retry(tmp_path, monkeypatch):
    marker = tmp_path / "quiesced-containers.json"
    marker.write_text(json.dumps({"start": [["db"], ["server"], ["slot-1", "slot-2"]]}))
    docker = Mock(side_effect=[None, None, subprocess.TimeoutExpired("docker", 20)])
    monkeypatch.setattr(drain_guest, "docker", docker)

    with pytest.raises(SystemExit, match="Could not restart the saved Paperclip"):
        drain_guest.main("resume", tmp_path / "paperclip-password")

    docker.assert_called_with("start", "slot-1", "slot-2", timeout=20)
    assert marker.is_file()
    docker.side_effect = None
    drain_guest.resume(marker)
    assert not marker.exists()


@pytest.fixture
def restoring_sandbox(tmp_path, monkeypatch):
    lab = cli.Sandbox("limactl", tmp_path, "campo-test")
    bindings = {"paperclip": 3100, "zulip": 3200, "forgejo": 3300}
    settings.atomic_json(lab.state, {"revision": "b" * 40, "ports": bindings})
    settings.atomic_json(lab.pending, {"mode": "upgrade", "snapshot": TAG})
    marker = tmp_path / "quiesced-containers.json"
    groups = [["db"], ["server"], [f"slot-{n}" for n in range(19)]]
    calls: list[tuple[str, ...]] = []

    def run(*args, **kwargs):
        calls.append(args)
        if args[:2] == ("snapshot", "apply"):
            marker.write_text(json.dumps({"start": groups}))

    def guest(*args, **kwargs):
        if args[:3] == ("python3", "-u", "-"):
            assert args[3] == "resume"
            assert kwargs["data"] == Path(drain_guest.__file__).read_bytes()
            drain_guest.main(args[3], tmp_path / "paperclip-password")
        elif args[:2] == ("docker", "ps"):
            assert not marker.exists()
            return b"".join(f"{name}\n".encode() for group in groups for name in group)
        else:
            assert args[0] == "cat"
            return b"fixture certificate"
        return b""

    monkeypatch.setattr(lab, "run", run)
    monkeypatch.setattr(lab, "guest", guest)
    monkeypatch.setattr(lab, "instance_status", lambda: "Stopped")
    monkeypatch.setattr(lab, "reconfigure", Mock())
    monkeypatch.setattr(vm, "require_free_ports", Mock())
    monkeypatch.setattr(lab, "urls", Mock())
    monkeypatch.setattr(upgrade, "refresh_bootstrap", Mock())
    monkeypatch.setattr(drain_guest, "docker", lambda *a, **_: calls.append(a))
    monkeypatch.setattr(ssl, "create_default_context", Mock())
    return lab, calls, groups


@pytest.mark.parametrize("available", [True, False])
def test_restore_waits_for_paperclip_health(restoring_sandbox, monkeypatch, available):
    lab, calls, groups = restoring_sandbox
    now = [0]

    def read(_host, port, path, _context):
        calls.append(("health", path))
        if port == 3100:
            return {"status": "ok" if available and now[0] >= 100 else "starting"}
        return {"zulip_version": "1", "status": "pass"}

    monkeypatch.setattr(health, "read_endpoint", read)
    monkeypatch.setattr(time, "monotonic", lambda: now[0])
    monkeypatch.setattr(
        time, "sleep", lambda seconds: now.__setitem__(0, now[0] + seconds)
    )

    if available:
        lifecycle.recover(lab)
        assert now[0] == 100
        assert not lab.pending.exists()
        assert lab.read()["recovery_snapshot"] == TAG
    else:
        with pytest.raises(
            RuntimeError, match="Timed out waiting for paperclip on host port 3100"
        ):
            lifecycle.recover(lab)
        assert now[0] == 226
        assert lab.pending.is_file()
        assert "recovery_snapshot" not in lab.read()
        lab.urls.assert_not_called()

    assert calls[0] == ("snapshot", "apply", lab.name, "--tag", TAG)
    assert calls[1][0] == "start"
    assert calls[1][-1] == lab.name
    assert calls[2:5] == [("start", *group) for group in groups]
    assert calls[5] == ("health", "/api/health")
