"""The staff CLI lists, hires and retires through the one staffing path."""

import argparse
import json
import subprocess
import sys

import pytest

from control_plane.sandbox import capacity, cli, services, staff, staffing, team

LEAD = "8c3e0b3c-1b1f-4a2b-9d5e-1f2a3b4c5d6e"
REVIEWER = "1f0a3890-969d-34a2-0595-0d3cac28b2fd"
AGENTS = [
    {
        "id": LEAD,
        "name": "Campo Agent",
        "role": "member",
        "lifecycleState": "ready",
        "adapterConfig": {"managedProfile": True, "timeoutSec": 14400},
        "metadata": {
            "campoIdentity": "lead",
            "campoRole": "product",
            "campoSeniority": "senior",
            "campoModel": "frontier",
        },
    },
    {
        "id": REVIEWER,
        "name": "Retired Reviewer",
        "role": "member",
        "lifecycleState": "terminated",
        "adapterConfig": {"managedProfile": True},
        "metadata": {"campoRetired": "reviewer"},
    },
    {
        "id": "a-human",
        "name": "The Owner",
        "role": "admin",
        "lifecycleState": "ready",
    },
]


READY = {"id": REVIEWER, "name": "Reviewer", "lifecycleState": "ready"}


class FakePaperclip(services.Api):
    """The company's agents, and the objects a hire and a retire reach."""

    def __init__(self):
        super().__init__("http://127.0.0.1:3000")
        self.authenticate("owner", "fixture")
        self.sent = []

    def call(self, path, body=None, *, method=None, form=False):
        self.sent.append((path, body))
        if path == "/api/companies/c/agents":
            return AGENTS
        return {"id": REVIEWER, "lifecycleState": "terminated"}

    def object(self, path):
        return self.call(path)


@pytest.fixture
def paperclip(tmp_path, monkeypatch):
    (tmp_path / team.POLICY).write_text(
        json.dumps({"companyId": "c", "projectId": "p"})
    )
    api = FakePaperclip()
    monkeypatch.setattr(team, "paperclip_owner", lambda directory, managed: api)
    return api


def test_list_prints_the_roster_columns(tmp_path, paperclip):
    result = staff.run(tmp_path, {"action": "list"})
    header, lead = result.splitlines()[:2]
    assert header.split() == [
        "identity",
        "name",
        "role",
        "seniority",
        "model",
        "run_timeout_seconds",
        "access",
        "state",
        "forgejo",
    ]
    assert lead.split() == [
        "lead",
        "Campo",
        "Agent",
        "product",
        "senior",
        "frontier",
        "14400",
        "member",
        "ready",
        f"pc-{LEAD.replace('-', '')}",
    ]
    # A human the sandbox did not staff is not on the roster.
    assert "Campo Agent" in result
    assert "The Owner" not in result


def test_list_can_ask_for_json_and_the_retired(tmp_path, paperclip):
    rows = json.loads(staff.run(tmp_path, {"action": "list", "json": True}))
    assert [row["identity"] for row in rows] == ["lead"]
    rows = json.loads(
        staff.run(tmp_path, {"action": "list", "json": True, "all": True})
    )
    assert [row["identity"] for row in rows] == ["lead", "reviewer"]
    assert rows[0]["run_timeout_seconds"] == 14400
    assert rows[1]["run_timeout_seconds"] is None
    assert rows[1]["model"] is None
    assert rows[1]["state"] == "terminated"


def test_add_hands_the_staffing_path_one_hire_request(tmp_path, paperclip, monkeypatch):
    hired, settled = [], []

    def hire(api, company, spec, *, directory=None):
        hired.append(spec)
        return READY

    monkeypatch.setattr(staffing, "hire", hire)
    monkeypatch.setattr(
        staffing,
        "settle",
        lambda api, directory, agent, spec: settled.append((agent, spec)),
    )
    result = staff.run(
        tmp_path,
        {
            "action": "add",
            "identity": "reviewer",
            "name": "Reviewer",
            "role": "review",
            "seniority": "standard",
            "model": "small",
            "instructions": "Review every pull request.",
            "can_hire": True,
            "reports_to": "lead",
        },
    )
    spec = hired[0]
    assert spec["identity"] == "reviewer"
    assert spec["role"] == "review"
    assert spec["seniority"] == "standard"
    assert spec["model"] == "small"
    assert spec["instructions"] == "Review every pull request."
    assert spec["permissions"] == {"canCreateAgents": True, "canAssignTasks": True}
    # --reports-to is an identity, and the hire takes the Paperclip agent id.
    assert spec["reports_to"] == LEAD
    assert settled == [(READY, spec)]
    assert "Hired Reviewer as reviewer" in result


def test_add_reads_instructions_from_a_file(tmp_path, paperclip, monkeypatch):
    brief = tmp_path / "soul.md"
    brief.write_text("Review every pull request.\n")
    hired = []

    def hire(api, company, spec, *, directory=None):
        hired.append(spec)
        return READY

    monkeypatch.setattr(staffing, "hire", hire)
    monkeypatch.setattr(staffing, "settle", lambda *args: None)
    staff.hiring(
        paperclip,
        tmp_path,
        "c",
        {"name": "Reviewer", "identity": "reviewer", "instructions": brief.read_text()},
    )
    assert hired[0]["instructions"] == "Review every pull request.\n"
    assert hired[0]["reports_to"] is None


def test_remove_retires_the_identity_and_reports_the_revoked_keys(
    tmp_path, paperclip, monkeypatch
):
    asked = []

    def retire(api, company, identity, *, reassign_to=None, directory=None):
        asked.append((identity, reassign_to))
        return {"agent": {"id": REVIEWER}, "revoked": 2}

    monkeypatch.setattr(staffing, "retire", retire)
    result = staff.run(
        tmp_path,
        {"action": "remove", "identity": "reviewer", "reassign_to": "lead"},
    )
    assert asked == [("reviewer", "lead")]
    assert "Retired reviewer" in result
    assert "revoked 2" in result
    # The CLI waited for the retirement to settle before reporting it.
    assert ("/api/agents/" + REVIEWER, None) in paperclip.sent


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
    compose = {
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

    api.call = call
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
        return capacity.subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(capacity.subprocess, "run", run)

    result = staff.run(directory, {"action": "remove", "identity": "worker"})
    assert retired == ["worker"]
    assert ran[0][1:6] == [*capacity.compose_command(paperclip)[1:6]]
    assert ran[0][-6:-3] == ["rm", "--stop", "--force"]
    assert set(ran[0][-3:]) == {
        "slot-11001",
        "slot-11001-dashboard",
        "slot-11001-store",
    }
    assert ran[1] == [
        "docker",
        "volume",
        "rm",
        "campo-sandbox-paperclip_slot-11001-supervisor",
    ]
    saved = json.loads((private / "paperclip.compose.json").read_text())
    assert set(saved["services"]) == {"slot-11002", "shared"}
    assert set(saved["volumes"]) == {"slot-11001-store", "slot-11002-store"}
    assert json.loads((paperclip / "site.compose.yaml").read_text()) == saved
    assert not token.exists()
    assert not (secrets / "dashboard-11001.dashboard").exists()
    assert capacity.retired_slot(private, "worker") == 11001
    assert [
        capacity.slot_uid(row) for row in team.entries(directory, team.REGISTRY)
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
    assert len(ran) == 2
    assert "Removed slot-11001" in result

    # A repeated remove retires nothing again and runs no Docker command.
    result = staff.run(directory, {"action": "remove", "identity": "worker"})
    assert retired == ["worker"]
    assert len(ran) == 2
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
    api.call = lambda path, body=None, **kwargs: (
        [worker]
        if path == "/api/companies/c/agents"
        else {"id": REVIEWER, "lifecycleState": "terminated"}
    )
    monkeypatch.setattr(team, "paperclip_owner", lambda directory, managed: api)
    monkeypatch.setattr(
        staffing,
        "retire",
        lambda *args, **kwargs: {"agent": {"id": REVIEWER}, "revoked": 0},
    )
    ran = []
    monkeypatch.setattr(
        capacity.subprocess,
        "run",
        lambda command, **kwargs: ran.append(command)
        or capacity.subprocess.CompletedProcess(command, 0),
    )

    result = staff.run(directory, {"action": "remove", "identity": "worker"})

    assert "Removed slot-11001 containers and compose entries." in result
    assert ran == [
        ["docker", "volume", "rm", "campo-sandbox-paperclip_slot-11001-supervisor"]
    ]
    assert team.entries(directory, team.REGISTRY) == []
    assert team.entries(directory, team.POLICY) == []


def test_a_command_the_cli_does_not_know_is_refused(tmp_path, paperclip):
    with pytest.raises(ValueError, match="Ask for one of"):
        staff.run(tmp_path, {"action": "promote"})


def test_a_sandbox_without_a_team_cannot_be_staffed(tmp_path):
    with pytest.raises(RuntimeError, match="no Paperclip team"):
        staff.run(tmp_path, {"action": "list"})


def test_the_command_sends_the_request_to_the_guest(tmp_path, monkeypatch):
    sent = []
    monkeypatch.setattr(
        cli, "operate", lambda parser, args: sent.append(vars(args).copy())
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "campo",
            "sandbox",
            "staff",
            "add",
            "reference",
            "--identity",
            "reviewer",
            "--name",
            "Reviewer",
            "--role",
            "review",
            "--model",
            "small",
            "--reports-to",
            "lead",
            "--can-hire",
        ],
    )
    cli.main()
    request = cli.staff_request(argparse.Namespace(**sent[0]))
    assert request == {
        "action": "add",
        "identity": "reviewer",
        "name": "Reviewer",
        "role": "review",
        "model": "small",
        "reports_to": "lead",
        "can_hire": True,
        "instructions": None,
    }
    monkeypatch.setattr(
        sys, "argv", ["campo", "sandbox", "staff", "list", "reference", "--all"]
    )
    cli.main()
    assert cli.staff_request(argparse.Namespace(**sent[-1])) == {
        "action": "list",
        "all": True,
        "json": False,
    }
    monkeypatch.setattr(
        sys,
        "argv",
        ["campo", "sandbox", "staff", "remove", "reference", "reviewer"],
    )
    cli.main()
    assert cli.staff_request(argparse.Namespace(**sent[-1])) == {
        "action": "remove",
        "identity": "reviewer",
        "reassign_to": None,
    }


def test_a_refused_command_shows_only_the_guest_reason(tmp_path, monkeypatch):
    lab = cli.Sandbox("limactl", tmp_path, "campo-reference")
    monkeypatch.setattr(lab, "instance_status", lambda: "Running")
    monkeypatch.setattr(lab, "read", dict)

    def refuse(*args, **kwargs):
        raise subprocess.CalledProcessError(1, args)

    monkeypatch.setattr(lab, "guest", refuse)
    with pytest.raises(SystemExit) as exit_:
        lab.staff({"action": "list"})
    assert exit_.value.code == 1


def test_a_stopped_sandbox_is_not_staffed(tmp_path, monkeypatch):
    lab = cli.Sandbox("limactl", tmp_path, "campo-reference")
    monkeypatch.setattr(lab, "instance_status", lambda: "Stopped")
    with pytest.raises(RuntimeError, match="Start the sandbox"):
        lab.staff({"action": "list"})


def test_retired_identity_is_refused_even_when_paperclip_hides_terminated(tmp_path):
    from unittest.mock import Mock

    agent = {
        "id": "a1",
        "name": "Ada",
        "lifecycleState": "ready",
        "adapterConfig": {"managedProfile": True},
        "metadata": {"campoIdentity": "ada", "campoRole": "engineering"},
    }
    terminated = {
        **agent,
        "lifecycleState": "terminated",
        "metadata": {"campoRetired": "ada"},
    }
    state = {"listed": [agent]}

    def handle(path, body=None, method=None):
        if path == "/api/companies/c/agents":
            # Real Paperclip omits terminated agents from this list.
            return list(state["listed"])
        if path == "/api/agents/a1/keys":
            return [{"id": "k1", "revokedAt": None}]
        if path == "/api/agents/a1/terminate":
            state["listed"] = []
            return {}
        if path.startswith("/api/agents/a1"):
            return terminated
        raise AssertionError(f"Unexpected call: {method} {path} {body}")

    api = Mock()
    api.call.side_effect = handle
    api.object.side_effect = lambda path: terminated
    result = staffing.retire(api, "c", "ada", directory=tmp_path)
    assert result["revoked"] == 1
    assert staffing.retired_identities(tmp_path) == {"ada": "a1"}
    with pytest.raises(RuntimeError, match="was retired"):
        staffing.hire(api, "c", {"identity": "ada", "name": "Ada"}, directory=tmp_path)
    listed = staffing.roster(api, "c", retired=True, directory=tmp_path)
    assert [row["identity"] for row in listed] == ["ada"]
    assert listed[0]["state"] == "terminated"


def test_settle_checks_model_against_policy_catalog(tmp_path, monkeypatch):
    from unittest.mock import Mock

    from control_plane.sandbox import hermes_dashboard, team

    agent_id = "11111111-1111-1111-1111-111111111111"
    profile = "paperclip-" + agent_id
    policy = {
        "companyId": "c",
        "staffing": {"models": {"codex-medium": {"name": "gpt-6.2-sol"}}},
    }
    (tmp_path / team.POLICY).write_text(json.dumps(policy))
    (tmp_path / team.REGISTRY).write_text(
        json.dumps([{"port": 18642, "adminUrl": "http://127.0.0.1:18643"}])
    )
    ready_row = {
        "id": agent_id,
        "name": "Ada",
        "lifecycleState": "ready",
        "adapterConfig": {
            "expectedProfile": profile,
            "apiBaseUrl": f"http://127.0.0.1:18642/p/{profile}",
        },
    }
    api = Mock()
    api.object.return_value = ready_row
    api.call.side_effect = lambda path, body=None, method=None: (
        [] if path.endswith("/keys") and body is None else {"id": "k1", "token": "tok"}
    )
    put_env = Mock()
    put_soul = Mock()
    monkeypatch.setattr(hermes_dashboard, "put_soul", put_soul)
    monkeypatch.setattr(hermes_dashboard, "put_env", put_env)

    with pytest.raises(
        RuntimeError, match=r"Add ghost-model to the sandbox model catalog\."
    ):
        staffing.settle(
            api,
            tmp_path,
            {"id": agent_id},
            {"identity": "ada", "name": "Ada", "model": "ghost-model"},
        )

    settled = staffing.settle(
        api,
        tmp_path,
        {"id": agent_id},
        {"identity": "ada", "name": "Ada", "model": "codex-medium"},
    )
    assert settled["id"] == agent_id
    put_env.assert_called_once()
    # Every settled SOUL ends with the default reuse and plain-English writing rules.
    soul = put_soul.call_args.args[2]
    assert soul.endswith(staffing.DEFAULT_RULES)
    assert staffing.MANAGER_BRIEF.endswith(staffing.WRITING_BRIEF)
    assert staffing.REUSE_BRIEF in soul


def test_add_forwards_access_and_skips_settle_for_existing_ready_agent(
    tmp_path, paperclip, monkeypatch
):
    from unittest.mock import Mock

    hired: list[dict[str, object]] = []
    settle = Mock()

    existing_lead = {
        **READY,
        "metadata": {
            "campoIdentity": "lead",
            "campoRole": "product",
            "campoModel": "claude-sonnet-medium",
        },
    }

    def fake_hire(api, company, spec, *, directory=None):
        hired.append(spec)
        return existing_lead if spec["identity"] == "lead" else READY

    monkeypatch.setattr(staffing, "hire", fake_hire)
    monkeypatch.setattr(staffing, "settle", settle)

    # First add: identity does not exist yet -> settles and forwards --access.
    staff.run(
        tmp_path,
        {
            "action": "add",
            "identity": "qa-bot",
            "name": "QA Bot",
            "role": "qa",
            "access": "qa",
        },
    )
    assert hired[-1]["access"] == "qa"
    assert settle.call_count == 1

    # Re-running add on an already-ready identity (lead) skips settle so keys/SOUL stay intact,
    # and reports the agent's actual role and model rather than the new request's values.
    rerun_out = staff.run(
        tmp_path,
        {
            "action": "add",
            "identity": "lead",
            "name": "Campo Agent",
            "role": "engineering",
            "model": "different-model",
        },
    )
    assert settle.call_count == 1
    assert "role product, model claude-sonnet-medium" in rerun_out


def test_retire_reassigns_direct_reports_before_terminate():
    from unittest.mock import Mock

    agents = [
        {
            "id": "mgr",
            "name": "Manager",
            "lifecycleState": "ready",
            "metadata": {"campoIdentity": "mgr", "campoRole": "engineering"},
        },
        {
            "id": "new-mgr",
            "name": "New Manager",
            "lifecycleState": "ready",
            "metadata": {"campoIdentity": "new-mgr", "campoRole": "engineering"},
        },
        {
            "id": "dev1",
            "name": "Dev 1",
            "lifecycleState": "ready",
            "reportsTo": "mgr",
            "metadata": {"campoIdentity": "dev1", "campoRole": "engineering"},
        },
    ]
    calls: list[tuple[str, str, object]] = []

    def handle(path, body=None, method=None):
        verb = method or ("POST" if body is not None else "GET")
        calls.append((verb, path, body))
        if path == "/api/companies/c/agents":
            return agents
        if path == "/api/agents/mgr/keys":
            return []
        return {}

    api = Mock()
    api.call.side_effect = handle
    api.object.return_value = agents[0]
    staffing.retire(api, "c", "mgr", reassign_to="new-mgr")

    patch_idx = next(
        i
        for i, c in enumerate(calls)
        if c == ("PATCH", "/api/agents/dev1", {"reportsTo": "new-mgr"})
    )
    term_idx = next(
        i for i, c in enumerate(calls) if c[:2] == ("POST", "/api/agents/mgr/terminate")
    )
    assert patch_idx < term_idx
