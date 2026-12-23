"""Retiring a worker slot through staff remove and capacity forget."""

import json
import subprocess
from pathlib import Path

import pytest

from control_plane.sandbox import (
    capacity,
    relay,
    services,
    staff,
    staffing,
    team,
    teardown,
    worker_limits,
)

REVIEWER = "1f0a3890-969d-34a2-0595-0d3cac28b2fd"


@pytest.fixture(autouse=True)
def no_claim_wait(monkeypatch):
    monkeypatch.setattr(teardown, "CLAIM_SECONDS", 0)


class FakePaperclip(services.Api):
    def __init__(self):
        super().__init__("http://127.0.0.1:3000")
        self.authenticate("owner", "fixture")
        self.sent = []

    def call(self, path, body=None, *, method=None, form=False):
        self.sent.append((path, body))
        if path == "/api/companies/c/agents":
            return []
        return {"id": REVIEWER, "lifecycleState": "terminated"}

    def object(self, path):
        return self.call(path)


def test_remove_tears_down_the_retired_worker_slot_once_and_is_idempotent(  # noqa: PLR0915
    tmp_path, monkeypatch
):
    private = tmp_path / "private"
    directory = private / "team"
    paperclip = tmp_path / "stack" / "paperclip"
    secrets = directory / "secrets"
    paperclip.mkdir(parents=True)
    secrets.mkdir(parents=True)
    (directory / team.POLICY).write_text(
        json.dumps({"companyId": "c", "projectId": "p"})
    )
    slot = (11001, 18642, 18643)
    other = (11002, 18644, 18645)
    (directory / team.REGISTRY).write_text(
        json.dumps([team.slot_entry(slot), team.slot_entry(other)])
    )
    token = secrets / "dashboard-11001"
    token.write_text("secret\n")
    (secrets / "dashboard-11001.dashboard").write_text("secret\n")
    compose: dict[str, object] = {
        "services": {
            "slot-11001": {},
            "slot-11001-dashboard": {},
            "slot-11001-store": {},
            "slot-11002": {},
            "shared": {},
        },
        "volumes": {
            "slot-11001-store": {},
            "slot-11001-supervisor": {},
            "slot-11002-store": {},
        },
    }
    (paperclip / "site.compose.yaml").write_text(json.dumps(compose))
    (private / "paperclip.compose.json").write_text(json.dumps(compose))
    worker = {
        "id": REVIEWER,
        "name": "Worker",
        "lifecycleState": "ready",
        "adapterConfig": {
            "managedProfile": True,
            "apiBaseUrl": "http://127.0.0.1:18642",
        },
        "metadata": {
            "campoIdentity": "worker",
            "campoRole": "product",
            "campoSeniority": "senior",
            "campoModel": "frontier",
        },
    }
    api = FakePaperclip()
    agents = [worker]

    def call(path, body=None, *, method=None, form=False):
        api.sent.append((path, body))
        if path == "/api/companies/c/agents":
            return agents
        return {"id": REVIEWER, "lifecycleState": "terminated"}

    monkeypatch.setattr(api, "call", call)
    monkeypatch.setattr(team, "paperclip_owner", lambda directory, managed: api)
    retired = []

    def retire(api, company, identity, *, reassign_to=None, directory=None):
        retired.append(identity)
        agents.clear()
        agents.append({**worker, "lifecycleState": "terminated"})
        (directory / staffing.RETIRED_LEDGER).write_text(
            json.dumps({"worker": REVIEWER})
        )
        return {"agent": {"id": REVIEWER}, "revoked": 1}

    monkeypatch.setattr(staffing, "retire", retire)
    ran = []

    def run(command, **kwargs):
        ran.append(command)
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr("control_plane.sandbox.capacity.subprocess.run", run)

    result = staff.run(directory, {"action": "remove", "identity": "worker"})
    assert retired == ["worker"]
    assert ran[0][1:6] == [*capacity.compose_command(paperclip)[1:6]]
    assert ran[0][-6:-3] == ["rm", "--stop", "--force"]
    assert set(ran[0][-3:]) == {
        "slot-11001",
        "slot-11001-dashboard",
        "slot-11001-store",
    }
    assert ran[1:] == [
        [
            "docker",
            "volume",
            "rm",
            "campo-sandbox-paperclip_slot-11001-supervisor",
        ],
        [
            "docker",
            "volume",
            "rm",
            "campo-sandbox-paperclip_slot-11001-relay-sockets",
        ],
    ]
    saved = json.loads((private / "paperclip.compose.json").read_text())
    assert set(saved["services"]) == {"slot-11002", "shared"}
    assert set(saved["volumes"]) == {"slot-11001-store", "slot-11002-store"}
    assert json.loads((paperclip / "site.compose.yaml").read_text()) == saved
    assert not token.exists()
    assert not (secrets / "dashboard-11001.dashboard").exists()
    assert capacity.retired_slot(private, "worker") == 11001
    assert [
        teardown.slot_uid(row) for row in team.entries(directory, team.REGISTRY)
    ] == [11002]
    assert (
        capacity.next_slot(
            team.slots(private), 18642, retired=capacity.retired_uids(private)
        )[0]
        == 11003
    )
    again = staff.run(directory, {"action": "remove", "identity": "worker"})
    assert "Removed slot-11001" in again
    assert retired == ["worker"]
    assert len(ran) == 3
    assert "Removed slot-11001" in result

    # A repeated remove retires nothing again and runs no Docker command.
    result = staff.run(directory, {"action": "remove", "identity": "worker"})
    assert retired == ["worker"]
    assert len(ran) == 3
    assert capacity.retired_slot(private, "worker") == 11001
    assert "Removed slot-11001" in result


def test_remove_refreshes_the_hire_policy_for_the_retired_slot(tmp_path, monkeypatch):
    private = tmp_path / "private"
    directory = private / "team"
    directory.mkdir(parents=True)
    slot = (11001, 18642, 18643)
    (directory / team.POLICY).write_text(
        json.dumps(
            {"companyId": "c", "projectId": "p", "slots": [team.slot_entry(slot)]}
        )
    )
    (directory / team.REGISTRY).write_text(json.dumps([team.slot_entry(slot)]))
    worker = {
        "id": REVIEWER,
        "name": "Worker",
        "lifecycleState": "ready",
        "adapterConfig": {
            "managedProfile": True,
            "apiBaseUrl": "http://127.0.0.1:18642",
        },
        "metadata": {"campoIdentity": "worker"},
    }
    api = FakePaperclip()
    monkeypatch.setattr(
        api,
        "call",
        lambda path, body=None, **kwargs: (
            [worker]
            if path == "/api/companies/c/agents"
            else {"id": REVIEWER, "lifecycleState": "terminated"}
        ),
    )
    monkeypatch.setattr(team, "paperclip_owner", lambda directory, managed: api)

    def retire(*args, **kwargs):
        worker["lifecycleState"] = "terminated"
        return {"agent": {"id": REVIEWER}, "revoked": 0}

    monkeypatch.setattr(staffing, "retire", retire)
    ran = []

    def run(command, **kwargs):
        ran.append(command)
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr("control_plane.sandbox.capacity.subprocess.run", run)

    result = staff.run(directory, {"action": "remove", "identity": "worker"})

    assert "Removed slot-11001 containers and compose entries." in result
    assert ran == [
        [
            "docker",
            "volume",
            "rm",
            "campo-sandbox-paperclip_slot-11001-supervisor",
        ],
        [
            "docker",
            "volume",
            "rm",
            "campo-sandbox-paperclip_slot-11001-relay-sockets",
        ],
    ]
    assert team.entries(directory, team.REGISTRY) == []
    assert team.entries(directory, team.POLICY) == []


def test_capacity_forgets_only_the_retired_slot_and_keeps_its_profile_volume(
    tmp_path, monkeypatch
):
    private = tmp_path / "private"
    directory = private / "team"
    (directory / "secrets").mkdir(parents=True)
    state = tmp_path / "stack"
    paperclip = state / "paperclip"
    paperclip.mkdir(parents=True)
    policy_slot = (11001, 18642, 18643)
    retired_slot = (11002, 18644, 18645)
    live_slot = (11003, 18646, 18647)
    (directory / team.POLICY).write_text(
        json.dumps(
            {
                "slots": [team.slot_entry(policy_slot)],
                "paperclipApiUrl": "http://127.0.0.1:18640",
            }
        )
    )
    (directory / team.REGISTRY).write_text(
        json.dumps([team.slot_entry(retired_slot), team.slot_entry(live_slot)])
    )
    capacity.note_retiring(private, retired_slot, "worker")
    services = {
        name: {"image": "fixture"}
        for slot in (policy_slot, retired_slot, live_slot)
        for name in (
            f"slot-{slot[0]}",
            f"slot-{slot[0]}-dashboard",
            f"slot-{slot[0]}-store",
        )
    }
    services.update(
        {
            relay.slot_service(retired_slot[0]): {},
            relay.server_service(retired_slot[0]): {},
            relay.slot_service(live_slot[0]): {},
        }
    )
    overlay = private / "paperclip.compose.json"
    overlay.write_text(
        json.dumps(
            {
                "services": dict(services),
                "volumes": {
                    f"slot-{retired_slot[0]}-store": {},
                    f"slot-{retired_slot[0]}-relay-sockets": {},
                    f"slot-{live_slot[0]}-store": {},
                },
            }
        )
    )
    site = paperclip / "site.compose.yaml"
    site.write_text(
        json.dumps(
            {
                "services": dict(services),
                "volumes": {
                    f"slot-{retired_slot[0]}-store": {},
                    f"slot-{retired_slot[0]}-relay-sockets": {},
                    f"slot-{live_slot[0]}-store": {},
                },
            }
        )
    )
    (directory / "hermes-slot-zones.json").write_text(
        json.dumps({"11002": "private", "11003": "research"})
    )
    runs: list[list[str]] = []

    def run(command, **kwargs):
        runs.append(command)
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(subprocess, "run", run)

    assert capacity.forget_slot(private, state, retired_slot[0]) == "removed"
    removed_names = {
        f"slot-{retired_slot[0]}",
        f"slot-{retired_slot[0]}-dashboard",
        f"slot-{retired_slot[0]}-store",
        relay.slot_service(retired_slot[0]),
        relay.server_service(retired_slot[0]),
    }
    command = runs[0]
    assert command[:15] == [
        "docker",
        "compose",
        "--project-name",
        "campo-sandbox-paperclip",
        "--project-directory",
        str(paperclip),
        "-f",
        "upstream/docker/docker-compose.yml",
        "-f",
        "compose.yaml",
        "-f",
        "site.compose.yaml",
        "rm",
        "--stop",
        "--force",
    ]
    assert set(command[15:]) == removed_names
    assert set(team.slots(private)) == {policy_slot, live_slot}
    assert team.workers(private) == [
        f"slot-{policy_slot[0]}",
        f"slot-{live_slot[0]}",
    ]
    assert worker_limits.reconcile(private, {}, retry=True)
    updated = json.loads(overlay.read_text())["services"]
    for name in team.workers(private):
        assert worker_limits.compose({}).items() <= updated[name].items()
    for path in (overlay, site):
        saved = json.loads(path.read_text())
        # The archived profile volume is kept; only the retired slot's socket
        # volume and its exact service entries go.
        assert f"slot-{retired_slot[0]}-store" in saved["volumes"]
        assert f"slot-{retired_slot[0]}-relay-sockets" not in saved["volumes"]
        assert f"slot-{live_slot[0]}-store" in saved["volumes"]
        assert removed_names.isdisjoint(saved["services"])
        assert f"slot-{live_slot[0]}" in saved["services"]
        assert f"slot-{policy_slot[0]}-dashboard" in saved["services"]
    assert json.loads((directory / "hermes-slot-zones.json").read_text()) == {
        "11003": "research"
    }
    policy = json.loads((directory / team.POLICY).read_text())
    assert [
        int(Path(row["adminTokenFile"]).name.removeprefix("dashboard-"))
        for row in policy["slots"]
    ] == [policy_slot[0]]
    assert [
        row["adminTokenFile"] for row in team.entries(directory, team.REGISTRY)
    ] == [team.slot_entry(live_slot)["adminTokenFile"]]
    # A repeated call finds nothing left to remove and does not touch another slot.
    assert capacity.forget_slot(private, state, retired_slot[0]) == "removed"
    assert len([item for item in runs if item[:2] == ["docker", "compose"]]) == 1


def test_capacity_refreshes_the_hire_policy_after_forgetting_a_slot(
    tmp_path, monkeypatch
):
    private = tmp_path / "private"
    directory = private / "team"
    directory.mkdir(parents=True)
    slot = (11001, 18642, 18643)
    (directory / team.POLICY).write_text(
        json.dumps(
            {
                "companyId": "company",
                "slots": [team.slot_entry(slot)],
                "staffing": {"models": {"fixture": "route"}},
            }
        )
    )
    (directory / team.REGISTRY).write_text(json.dumps([team.slot_entry(slot)]))
    capacity.note_retiring(private, slot, "identity")

    def run(command, **kwargs):
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(subprocess, "run", run)
    assert capacity.forget_slot(private, tmp_path, slot[0]) == "removed"
    policy = json.loads((directory / team.POLICY).read_text())
    assert policy["slots"] == []
    assert policy["companyId"] == "company"
    assert policy["staffing"] == {"models": {"fixture": "route"}}
    assert team.slots(private) == []


@pytest.mark.parametrize(
    ("after_state", "expect_recorded"),
    [("ready", False), ("terminating", True)],
)
def test_refused_remove_clears_pending_entry_only_while_agent_is_live(
    tmp_path, monkeypatch, after_state, expect_recorded
):
    private = tmp_path / "private"
    directory = private / "team"
    directory.mkdir(parents=True)
    slot = (11001, 18642, 18643)
    (directory / team.POLICY).write_text(
        json.dumps(
            {"companyId": "c", "projectId": "p", "slots": [team.slot_entry(slot)]}
        )
    )
    (directory / team.REGISTRY).write_text(json.dumps([team.slot_entry(slot)]))
    worker = {
        "id": REVIEWER,
        "name": "Worker",
        "lifecycleState": "ready",
        "adapterConfig": {
            "managedProfile": True,
            "apiBaseUrl": "http://127.0.0.1:18642",
        },
        "metadata": {"campoIdentity": "worker"},
    }
    api = FakePaperclip()
    monkeypatch.setattr(api, "call", lambda *a, **kw: [worker])
    monkeypatch.setattr(
        api, "object", lambda *a, **kw: {**worker, "lifecycleState": after_state}
    )
    monkeypatch.setattr(team, "paperclip_owner", lambda directory, managed: api)

    def fail_retire(*args, **kwargs):
        raise RuntimeError("Reassign direct reports first.")

    monkeypatch.setattr(staffing, "retire", fail_retire)
    with pytest.raises(RuntimeError, match="Reassign direct reports"):
        staff.run(directory, {"action": "remove", "identity": "worker"})
    if expect_recorded:
        assert capacity.retired_slot(private, "worker") == 11001
        assert capacity.retired_uids(private) == [11001]
    else:
        assert capacity.retired_slot(private, "worker") is None
        assert capacity.retired_uids(private) == []
