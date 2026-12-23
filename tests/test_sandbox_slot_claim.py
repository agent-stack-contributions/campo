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
