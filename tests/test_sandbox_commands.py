"""Exercise the sandbox status and doctor guest report calls."""

import subprocess
from unittest.mock import Mock

import pytest

from control_plane.sandbox import cli


@pytest.fixture
def sandbox(tmp_path, monkeypatch):
    lab = cli.Sandbox("limactl", tmp_path, "campo-work")
    lab.state.touch()
    config = {
        "revision": "abc",
        "ports": {"paperclip": 3100, "zulip": 3101, "forgejo": 3102},
    }
    monkeypatch.setattr(lab, "instance_status", lambda: "Running")
    monkeypatch.setattr(lab, "source", lambda config: "/staged")
    monkeypatch.setattr(lab, "read", lambda: config)
    return lab, config


@pytest.mark.parametrize("command", ["status", "doctor"])
@pytest.mark.parametrize("published", [False, True])
def test_both_commands_call_guest_report(sandbox, monkeypatch, command, published):
    lab, config = sandbox
    guest = Mock(return_value=b"")
    monkeypatch.setattr(lab, "guest", guest)
    board = "http://127.0.0.1:3100"
    if published:
        config["access"] = {"domain": "example.test", "port": 8443}
        board = "https://paperclip-work.example.test:8443"
    getattr(lab, command)()
    operations = [call.args[7:] for call in guest.call_args_list]
    assert ("check", "recovery") in operations
    assert ("recovery", "3100", board) in operations
    normal = ("install", "--status") if command == "status" else ("doctor",)
    assert normal in operations


@pytest.mark.parametrize("old_guest", [False, True])
def test_status_keeps_working_when_report_is_unavailable(
    sandbox, monkeypatch, capsys, old_guest
):
    lab, _ = sandbox

    def guest(*args, **_kwargs):
        if old_guest and args[7:] == ("check", "recovery"):
            raise subprocess.CalledProcessError(1, args)
        if args[7] == "recovery":
            raise subprocess.TimeoutExpired(args, 20)
        return b""

    monkeypatch.setattr(lab, "guest", guest)
    lab.status()
    out = capsys.readouterr().out
    assert "Last applied revision: abc" in out
    assert ("upgrade the sandbox" if old_guest else "unavailable or incomplete") in out


def test_stopped_status_does_not_call_guest(sandbox, monkeypatch):
    lab, _ = sandbox
    monkeypatch.setattr(lab, "instance_status", lambda: "Stopped")
    guest = Mock()
    monkeypatch.setattr(lab, "guest", guest)
    lab.status()
    guest.assert_not_called()
