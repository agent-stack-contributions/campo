"""A retired worker slot that a new hire claims before Campo removes it."""

import json
import subprocess

import pytest

from control_plane.sandbox import capacity, services, staff, staffing, team, teardown

REVIEWER = "1f0a3890-969d-34a2-0595-0d3cac28b2fd"


@pytest.mark.parametrize("retry", [False, True])
def test_remove_keeps_a_slot_that_a_new_worker_already_claimed(
    tmp_path, monkeypatch, retry
):
    """A hire can claim the freed port before the teardown or after one failed."""
    private = tmp_path / "private"
    directory = private / "team"
    (directory / "secrets").mkdir(parents=True)
    paperclip = tmp_path / "stack" / "paperclip"
    paperclip.mkdir(parents=True)
    slot = (11001, 18642, 18643)
    (directory / team.POLICY).write_text(json.dumps({"companyId": "c"}))
    (directory / team.REGISTRY).write_text(json.dumps([team.slot_entry(slot)]))
    token = directory / "secrets" / "dashboard-11001"
    token.write_text("the new worker's token\n")
    site = paperclip / "site.compose.yaml"
    site.write_text(json.dumps({"services": {"slot-11001": {}}}))
    (directory / staffing.RETIRED_LEDGER).write_text(json.dumps({"worker": REVIEWER}))
    capacity.note_retiring(private, slot, "worker")
    api = services.Api("http://127.0.0.1:3000")
    rows: list[dict[str, object]] = []
    offered: list[object] = []

    def call(path, body=None, *, method=None, form=False):
        if path == "/api/companies/c/agents":
            offered.append(team.entries(directory, team.REGISTRY))
            return rows
        return {"id": REVIEWER, "lifecycleState": "terminated"}

    monkeypatch.setattr(teardown, "CLAIM_SECONDS", 0)
    monkeypatch.setattr(api, "call", call)
    monkeypatch.setattr(api, "object", call)
    monkeypatch.setattr(team, "paperclip_owner", lambda directory, managed: api)
    commands: list[object] = []

    def run(command, **kwargs):
        commands.append(command)
        raise subprocess.CalledProcessError(1, command)

    monkeypatch.setattr(subprocess, "run", run)
    request = {"action": "remove", "identity": "worker"}
    if retry:
        with pytest.raises(RuntimeError, match="Could not remove slot-11001"):
            staff.run(directory, request)
        assert team.slots(private) == [slot]
        commands.clear()
    rows.append(
        {
            "id": "new",
            "lifecycleState": "preparing",
            "adapterConfig": {"apiBaseUrl": "http://127.0.0.1:18642/p/new"},
        }
    )
    with pytest.raises(RuntimeError, match="a new worker already uses slot-11001"):
        staff.run(directory, request)
    # Campo stopped offering the slot before it asked who uses it.
    assert offered[-1] == []
    assert commands == []
    assert team.slots(private) == [slot]
    assert token.read_text() == "the new worker's token\n"
    assert "slot-11001" in json.loads(site.read_text())["services"]


@pytest.fixture
def pending(tmp_path, monkeypatch):
    """A registered slot whose first worker is retired but not torn down."""
    private = tmp_path / "private"
    directory = private / "team"
    directory.mkdir(parents=True)
    (tmp_path / "stack" / "paperclip").mkdir(parents=True)
    slot = (11001, 18642, 18643)
    (directory / team.REGISTRY).write_text(json.dumps([team.slot_entry(slot)]))
    capacity.note_retiring(private, slot, "first", profile="paperclip-1")
    monkeypatch.setattr(teardown, "CLAIM_SECONDS", 0)
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda command, **kwargs: subprocess.CompletedProcess(command, 0),
    )
    return private, tmp_path / "stack", slot


def test_a_retry_finds_the_slot_of_the_worker_that_claimed_it(pending, monkeypatch):
    private, state, slot = pending
    assert not capacity.note_retiring(private, slot, "second", profile="paperclip-2")
    assert capacity.retired_slot(private, "first") is None

    def stuck(names):
        raise RuntimeError("volume is in use")

    with monkeypatch.context() as patch:
        patch.setattr(teardown, "remove_volumes", stuck)
        with pytest.raises(RuntimeError, match="volume is in use"):
            capacity.forget_slot(private, state, slot[0])
    uid = capacity.retired_slot(private, "second")
    assert uid is not None
    assert uid == slot[0]
    assert capacity.forget_slot(private, state, uid) == "removed"
    assert team.slots(private) == []
    # A finished entry keeps its worker's name.
    capacity.note_retiring(private, slot, "third")
    assert capacity.retired_slot(private, "second") == slot[0]


def test_an_interrupted_removal_puts_the_slot_back(pending, monkeypatch):
    private, state, slot = pending

    def interrupt(seconds):
        assert team.slots(private) == []
        raise KeyboardInterrupt

    monkeypatch.setattr("control_plane.sandbox.teardown.time.sleep", interrupt)
    with pytest.raises(KeyboardInterrupt):
        capacity.forget_slot(private, state, slot[0])
    assert team.slots(private) == [slot]


def test_a_retry_after_a_killed_removal_still_checks_for_a_claim(pending):
    private, state, slot = pending
    # A killed process can't put the slot back on the hire list.
    (private / "team" / team.REGISTRY).write_text("[]")
    asked: list[int] = []

    def claimed(port):
        asked.append(port)
        return True

    with pytest.raises(RuntimeError, match="a new worker already uses"):
        capacity.forget_slot(private, state, slot[0], in_use=claimed)
    assert asked == [slot[1]]
    assert capacity.retired_slots(private)[0]["teardown"] == "pending"
