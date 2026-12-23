"""Teardown safety, lock scope and policy consistency for retired slots."""

import json
import os
import subprocess
import threading

import pytest

from control_plane.sandbox import (
    capacity,
    relay,
    team,
    teardown,
    worker_parking,
    worker_runtime,
    zone_placement,
)
from tests.slot_docker_fixture import SlotDocker


@pytest.fixture(autouse=True)
def no_claim_wait(monkeypatch):
    monkeypatch.setattr(teardown, "CLAIM_SECONDS", 0)


def test_failed_removal_keeps_the_slot_from_new_hires_until_a_retry_finishes(
    tmp_path, monkeypatch
):
    private = tmp_path / "private"
    directory = private / "team"
    (directory / "secrets").mkdir(parents=True)
    state = tmp_path / "stack"
    paperclip = state / "paperclip"
    paperclip.mkdir(parents=True)
    slot = (11001, 18642, 18643)
    (directory / team.POLICY).write_text(
        json.dumps({"slots": [team.slot_entry(slot)], "companyId": "c"})
    )
    (directory / team.REGISTRY).write_text(json.dumps([team.slot_entry(slot)]))
    capacity.note_retiring(private, slot, "worker", profile="paperclip-1")
    services: dict[str, dict[str, object]] = {
        name: {} for name in ("slot-11001", "slot-11001-dashboard", "slot-11001-store")
    }
    services[relay.slot_service(11001)] = {}
    services[relay.server_service(11001)] = {}
    overlay = private / "paperclip.compose.json"
    site = paperclip / "site.compose.yaml"
    for path in (overlay, site):
        path.write_text(
            json.dumps(
                {
                    "services": dict(services),
                    "volumes": {
                        "slot-11001-store": {},
                        "slot-11001-supervisor": {},
                        "slot-11001-relay-sockets": {},
                    },
                }
            )
        )
    (directory / "hermes-slot-zones.json").write_text(json.dumps({"11001": "research"}))
    token = directory / "secrets" / "dashboard-11001"
    dashboard = directory / "secrets" / "dashboard-11001.dashboard"
    relay_cfg = directory / f"{relay.slot_service(11001)}.cfg"
    server_cfg = directory / f"{relay.server_service(11001)}.cfg"
    for path in (token, dashboard, relay_cfg, server_cfg):
        path.write_text("retired credential\n")
    docker = SlotDocker("slot-11001", "slot-11001-dashboard")
    docker.stuck_volume = True
    monkeypatch.setattr(subprocess, "run", docker)
    with pytest.raises(RuntimeError, match="volume is in use"):
        capacity.forget_slot(private, state, 11001)
    # The containers are gone, so no new worker may get this slot or its ports.
    assert docker.containers == {}
    assert team.slots(private) == []
    assert capacity.next_slot(
        team.slots(private),
        3000,
        retired=capacity.retired_uids(private),
        held=capacity.held_ports(private),
    ) == (11002, 18644, 18645)
    rows = capacity.retired_slots(private)
    assert rows[0]["teardown"] == "pending"
    assert rows[0]["profile"] == "paperclip-1"
    assert str(rows[0]["retiredAt"]).endswith("Z")
    # The retry finishes once Docker can remove the volumes.
    docker.stuck_volume = False
    assert capacity.forget_slot(private, state, 11001) == "removed"
    assert capacity.retired_slots(private)[0]["teardown"] == "done"
    assert capacity.held_ports(private) == []
    assert not token.exists()
    assert not dashboard.exists()
    assert not relay_cfg.exists()
    assert not server_cfg.exists()
    assert json.loads((directory / "hermes-slot-zones.json").read_text()) == {}
    assert capacity.forget_slot(private, state, 11001) == "removed"


def test_remove_tolerates_a_volume_that_is_already_gone(tmp_path, monkeypatch):
    private = tmp_path / "private"
    directory = private / "team"
    directory.mkdir(parents=True)
    state = tmp_path / "stack"
    slot = (11001, 18642, 18643)
    capacity.note_retiring(private, slot, "worker")
    commands = []

    def run(command, **kwargs):
        if command[1] == "ps":
            return subprocess.CompletedProcess(command, 0, stdout="")
        commands.append(command)
        return subprocess.CompletedProcess(
            command,
            1,
            stderr=(
                "Error response from daemon: get "
                "campo-sandbox-paperclip_slot-11001-supervisor: no such volume"
            ),
        )

    monkeypatch.setattr(subprocess, "run", run)
    assert capacity.forget_slot(private, state, 11001) == "removed"
    assert [command[-1] for command in commands] == [
        "campo-sandbox-paperclip_slot-11001-supervisor",
        "campo-sandbox-paperclip_slot-11001-relay-sockets",
    ]
    assert commands[0][:3] == ["docker", "volume", "rm"]


def test_remove_finds_containers_that_no_compose_file_lists(tmp_path, monkeypatch):
    private = tmp_path / "private"
    (private / "team").mkdir(parents=True)
    state = tmp_path / "stack"
    site = state / "paperclip/site.compose.yaml"
    site.parent.mkdir(parents=True)
    capacity.note_retiring(private, (11001, 18642, 18643), "worker")
    # An apply after a failed removal writes Compose files without the slot.
    site.write_text(json.dumps({"services": {"slot-11002": {}}}))
    docker = SlotDocker("slot-11001", "slot-11002", "slot-110010")
    monkeypatch.setattr(subprocess, "run", docker)
    assert capacity.forget_slot(private, state, 11001) == "removed"
    assert docker.changes[:2] == [["stop", "id-slot-11001"], ["rm", "id-slot-11001"]]
    assert set(docker.containers.values()) == {"slot-11002", "slot-110010"}


def test_remove_volumes_does_not_let_a_missing_name_hide_a_failure(monkeypatch):
    calls = []

    def run(command, **kwargs):
        name = command[-1]
        calls.append(name)
        if name.endswith("supervisor"):
            return subprocess.CompletedProcess(command, 1, stderr="no such volume")
        return subprocess.CompletedProcess(command, 1, stderr="permission denied")

    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(RuntimeError, match="relay-sockets: permission denied"):
        teardown.remove_volumes(["slot-1-supervisor", "slot-1-relay-sockets"])
    # Each name gets its own call, so the missing volume did not stop checking
    # the next one.
    assert calls == ["slot-1-supervisor", "slot-1-relay-sockets"]


def test_remove_volumes_stops_on_a_real_failure(monkeypatch):
    calls = []

    def run(command, **kwargs):
        name = command[-1]
        calls.append(name)
        if name.endswith("supervisor"):
            return subprocess.CompletedProcess(command, 1, stderr="volume is in use")
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(RuntimeError, match="slot-1-supervisor"):
        teardown.remove_volumes(["slot-1-supervisor", "slot-1-relay-sockets"])
    assert calls == ["slot-1-supervisor"]


def test_restore_starts_every_temporary_file_at_0600(tmp_path, monkeypatch):
    secret = tmp_path / "dashboard-11001"
    public = tmp_path / "hermes-slot-zones.json"
    secret.write_text("old secret\n")
    secret.chmod(0o600)
    public.write_text('{"11001": "research"}\n')
    public.chmod(0o644)
    saved = teardown.snapshot([secret, public])
    secret.write_text("new")
    public.write_text("{}")
    seen = []
    original = os.fchmod

    def record(descriptor, mode):
        seen.append(mode)
        original(descriptor, mode)

    monkeypatch.setattr(os, "fchmod", record)
    teardown.restore(saved)
    assert secret.read_text() == "old secret\n"
    assert public.read_text() == '{"11001": "research"}\n'
    assert secret.stat().st_mode & 0o777 == 0o600
    assert public.stat().st_mode & 0o777 == 0o644
    # The mode is 0600 first and only widened after the write for the 0644 file.
    assert seen == [0o600, 0o600, 0o600, 0o644]
    assert not list(tmp_path.glob(".*.restore"))


def test_next_slot_skips_a_retired_uid_even_with_an_empty_registry():
    assert capacity.next_slot([], 18642, retired={11001})[0] == 11002
    assert capacity.next_slot([], 18642, retired={11001, 11002})[0] == 11003


def test_deployment_lock_is_reentrant_and_excludes_another_thread(tmp_path):
    private = tmp_path / "private"
    private.mkdir()
    outcome = []

    def contender():
        try:
            with team.deployment_lock(private, blocking=False):
                outcome.append("acquired")
        except BlockingIOError:
            outcome.append("blocked")

    with team.deployment_lock(private):
        with team.deployment_lock(private):
            worker = threading.Thread(target=contender)
            worker.start()
            worker.join(timeout=5)
            assert not worker.is_alive()
            assert outcome == ["blocked"]
    worker = threading.Thread(target=contender)
    worker.start()
    worker.join(timeout=5)
    assert outcome == ["blocked", "acquired"]


def test_removed_slot_leaves_registry_overlay_and_reconcile_in_step(
    tmp_path, monkeypatch
):
    private = tmp_path / "private"
    directory = private / "team"
    directory.mkdir(parents=True)
    state = tmp_path / "stack"
    paperclip = state / "paperclip"
    paperclip.mkdir(parents=True)
    gone = (11001, 18642, 18643)
    kept = (11002, 18644, 18645)
    (directory / team.POLICY).write_text(
        json.dumps({"slots": [team.slot_entry(gone), team.slot_entry(kept)]})
    )
    (directory / team.REGISTRY).write_text(
        json.dumps([team.slot_entry(gone), team.slot_entry(kept)])
    )
    services: dict[str, dict[str, object]] = {
        name: {}
        for slot in (gone, kept)
        for name in (
            f"slot-{slot[0]}",
            f"slot-{slot[0]}-dashboard",
            f"slot-{slot[0]}-store",
        )
    }
    services["shared"] = {}
    for path in (private / "paperclip.compose.json", paperclip / "site.compose.yaml"):
        path.write_text(json.dumps({"services": services}))
    capacity.note_retiring(private, gone, "worker")
    zone_placement.record(directory, gone[0], "private")
    # A later worker on the freed ports must not start out parked or pinned.
    worker_parking.refresh(private, add={"head": gone[1], "secretary": kept[1]})
    for uid in (gone[0], kept[0]):
        worker_runtime.mark(private, uid, stopped=True)
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda command, **kwargs: subprocess.CompletedProcess(command, 0),
    )
    assert capacity.forget_slot(private, state, gone[0]) == "removed"
    assert worker_runtime.parked(private) == {kept[0]}
    pins = json.loads((private / worker_parking.PINS).read_text())
    assert pins == {"secretary": kept[1]}
    assert set(team.slots(private)) == {kept}
    for path in (private / "paperclip.compose.json", paperclip / "site.compose.yaml"):
        saved = json.loads(path.read_text())
        assert set(saved["services"]) == {
            "slot-11002",
            "slot-11002-dashboard",
            "slot-11002-store",
            "shared",
        }
    # A reconcile after the removal sees no placement for the gone UID and
    # never tries to deploy a registry slot with no overlay service.
    zone_placement.reconcile(tmp_path, private, state)
    assert zone_placement.zones(directory) == {}


def test_forget_slot_waits_for_dashboard_lease_and_stop_idle_exits(
    tmp_path, monkeypatch
):
    from control_plane.sandbox import dashboard_lease, install_time

    private = tmp_path / "private"
    state = tmp_path / "state"
    directory = private / "team"
    paperclip = state / "paperclip"
    paperclip.mkdir(parents=True)
    slot = (11001, 18642, 18643)
    (directory / team.POLICY).parent.mkdir(parents=True, exist_ok=True)
    (directory / team.REGISTRY).write_text(json.dumps([team.slot_entry(slot)]))
    (directory / team.POLICY).write_text(json.dumps({"slots": [team.slot_entry(slot)]}))
    services: dict[str, dict[str, object]] = {
        f"slot-{slot[0]}": {},
        f"slot-{slot[0]}-dashboard": {},
        f"slot-{slot[0]}-store": {},
    }
    for path in (private / "paperclip.compose.json", paperclip / "site.compose.yaml"):
        path.write_text(json.dumps({"services": services}))
    capacity.note_retiring(private, slot, "worker")
    monkeypatch.setattr(dashboard_lease, "start_dashboard", lambda *_: None)
    monkeypatch.setattr(worker_runtime, "ensure_locked", lambda *_, **_kw: None)
    monkeypatch.setattr(
        install_time,
        "remaining",
        lambda _limit: 0.0,
    )
    compose = []

    def fake_run(command, **kwargs):
        compose.append(command)
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(subprocess, "run", fake_run)
    with dashboard_lease.held(private, state, slot[0]):
        with pytest.raises(dashboard_lease.Busy):
            capacity.forget_slot(private, state, slot[0])
        assert not compose
        assert json.loads((directory / capacity.RETIRED).read_text())[0][
            "teardown"
        ] == ("pending")
    monkeypatch.setattr(install_time, "remaining", lambda limit: limit)
    assert capacity.forget_slot(private, state, slot[0]) == "removed"
    assert compose
    compose.clear()
    monkeypatch.setattr(dashboard_lease, "GRACE", 0)
    monkeypatch.setattr(
        dashboard_lease,
        "compose",
        lambda *args: compose.append(args),
    )
    dashboard_lease.stop_idle(private, state, slot[0], wait=True)
    assert not compose
