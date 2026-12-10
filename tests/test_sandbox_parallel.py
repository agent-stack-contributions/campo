"""Host-side guards for running several sandboxes on one host."""

import socket
from pathlib import Path

import pytest

from control_plane.sandbox import cli, settings, testenv, vault


def record(path: Path, value: dict[str, object]) -> None:
    settings.atomic_json(path, value)


def test_new_sandbox_skips_ports_saved_by_a_stopped_sandbox(tmp_path, monkeypatch):
    record(
        tmp_path / "campo-reference.json",
        {"ports": {"paperclip": 41001, "zulip": 41002, "forgejo": 41003}},
    )
    record(
        tmp_path / "campo-draft.pending.json",
        {"target": {"ports": {"paperclip": 41004}}},
    )
    record(tmp_path / "campo-x.backup.json", {"ports": {"zulip": 49998}})
    record(tmp_path / "campo-second.json", {"ports": {"zulip": 41005}})
    taken = cli.claimed_ports(tmp_path, "campo-second")
    assert taken == {41001, 41002, 41003, 41004}

    offered = iter([41002, 41006, 41004, 41007, 41008])

    class Probe:
        port = 0

        def bind(self, _address: tuple[str, int]) -> None:
            self.port = next(offered)

        def getsockname(self) -> tuple[str, int]:
            return ("127.0.0.1", self.port)

        def close(self) -> None:
            pass

    monkeypatch.setattr(socket, "socket", Probe)
    assert cli.ports(taken) == {"paperclip": 41006, "zulip": 41007, "forgejo": 41008}


def test_vault_belongs_to_one_sandbox_on_the_host(tmp_path):
    state = tmp_path / "state"
    state.mkdir()
    notes = tmp_path / "notes"
    (notes / "project").mkdir(parents=True)
    record(state / "campo-reference.json", {"vault": {"path": str(notes)}})
    record(
        state / "campo-pending.pending.json",
        {"mode": "install", "target": {"vault": {"path": str(tmp_path / "draft")}}},
    )
    record(state / "campo-plain.json", {})
    record(state / "campo-x.backup.json", {"vault": {"path": str(tmp_path)}})
    vault.require_exclusive(notes.resolve(), state, "campo-reference")
    vault.require_exclusive((tmp_path / "other").resolve(), state, "campo-second")
    for shared in (notes, notes / "project", tmp_path, tmp_path / "draft"):
        with pytest.raises(ValueError, match="already mounts this vault"):
            vault.require_exclusive(shared.resolve(), state, "campo-second")


def test_test_ssh_port_belongs_to_one_sandbox(tmp_path):
    reference = cli.Sandbox("limactl", tmp_path, "campo-reference")
    second = cli.Sandbox("limactl", tmp_path, "campo-second")
    record(reference.state, {"instance_id": "a" * 32})
    record(second.state, {"instance_id": "b" * 32})
    environment = testenv.parent_directory(reference) / "smoke"
    environment.mkdir(parents=True)
    record(environment / "environment.json", {"port": 27643})
    testenv.claimed_elsewhere(reference, 27643)
    testenv.claimed_elsewhere(second, 27644)
    with pytest.raises(ValueError, match="another sandbox's test VM"):
        testenv.claimed_elsewhere(second, 27643)
