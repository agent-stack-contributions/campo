"""The owner gives the sandbox team a task or a comment through Paperclip."""

import json
import subprocess
import sys

import pytest

from control_plane.sandbox import cli, owner_task, services, team

AGENTS = [
    {"id": "a-lead", "name": "Campo Agent", "status": "idle"},
    {"id": "a-eng", "name": "Engineering", "status": "idle"},
    {"id": "a-old", "name": "Product", "status": "terminated"},
]


class FakePaperclip(services.Api):
    """Replays tasks by idempotency key, as Paperclip does, and records calls."""

    def __init__(self):
        super().__init__("http://127.0.0.1:3000")
        self.authenticate("owner", "fixture")
        self.sent, self.created = [], {}

    def call(self, path, body=None, *, method=None, form=False):
        self.sent.append((path, body))
        if path == "/api/companies/c/agents":
            return AGENTS
        if path == "/api/projects/p":
            return {"leadAgentId": "a-lead"}
        if path == "/api/companies/c/issues":
            key = body["idempotencyKey"]
            number = len(self.created) + 1
            self.created.setdefault(
                key, dict(body, id=f"t{number}", identifier=f"CAM-{number}")
            )
            return self.created[key]
        if path == "/api/issues/CAM-16":
            return {"id": "t16", "identifier": "CAM-16", "projectId": "p"}
        if path == "/api/issues/OTHER-1":
            return {"id": "x1", "identifier": "OTHER-1", "projectId": "elsewhere"}
        return None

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


def test_the_lead_gets_the_task_in_the_sandbox_project(tmp_path, paperclip):
    request = {"to": "lead", "title": "Plan", "body": "Read the vision."}
    result = owner_task.run(tmp_path, request)
    assert result == "Assigned CAM-1 to Campo Agent: Plan"
    _, body = paperclip.sent[-1]
    assert body["assigneeAgentId"] == "a-lead"
    assert body["projectId"] == "p"
    assert body["status"] == "todo"
    # Sending the same brief again returns the same task.
    assert owner_task.run(tmp_path, request) == result
    assert len(paperclip.created) == 1


def test_a_teammate_is_found_by_name(tmp_path, paperclip):
    result = owner_task.run(
        tmp_path, {"to": "engineering", "title": "Fix", "body": "Details."}
    )
    assert result == "Assigned CAM-1 to Engineering: Fix"


@pytest.mark.parametrize("name", ["Product", "Nobody"])
def test_an_unknown_or_terminated_agent_is_refused(tmp_path, paperclip, name):
    with pytest.raises(ValueError, match=f"No single team agent named {name}"):
        owner_task.run(tmp_path, {"to": name, "title": "T", "body": "B"})
    assert not paperclip.created


def test_a_comment_goes_only_to_a_sandbox_task(tmp_path, paperclip):
    assert (
        owner_task.run(tmp_path, {"issue": "CAM-16", "body": "Go ahead."})
        == "Commented on CAM-16 as the owner."
    )
    assert paperclip.sent[-1] == ("/api/issues/t16/comments", {"body": "Go ahead."})
    with pytest.raises(ValueError, match="not a task in the sandbox project"):
        owner_task.run(tmp_path, {"issue": "OTHER-1", "body": "Hello."})


@pytest.mark.parametrize(
    ("request_", "message"),
    [
        ({"to": "lead", "title": "T", "body": "  "}, "message of 1"),
        (
            {"to": "lead", "title": "T", "body": "x" * (owner_task.MAX_TEXT + 1)},
            "message of 1",
        ),
        ({"to": "lead", "title": "x" * 201, "body": "B"}, "title of 1"),
    ],
)
def test_empty_or_oversized_text_is_refused(tmp_path, paperclip, request_, message):
    with pytest.raises(ValueError, match=message):
        owner_task.run(tmp_path, request_)


def test_a_sandbox_without_a_team_has_no_one_to_ask(tmp_path):
    with pytest.raises(RuntimeError, match="no Paperclip team"):
        owner_task.run(tmp_path, {"to": "lead", "title": "T", "body": "B"})


def test_the_command_sends_the_brief_to_the_guest(tmp_path, monkeypatch):
    brief = tmp_path / "brief.md"
    brief.write_text("Plan the next improvements.")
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
            "task",
            "reference",
            "--to",
            "lead",
            "--title",
            "Plan",
            "--body-file",
            str(brief),
        ],
    )
    cli.main()
    assert sent[0]["to"] == "lead"
    assert sent[0]["title"] == "Plan"
    monkeypatch.setattr(
        sys,
        "argv",
        ["campo", "sandbox", "task", "reference", "--to", "lead", "--body-file", "-"],
    )
    with pytest.raises(SystemExit):
        cli.main()


def test_a_refused_request_shows_only_the_guest_reason(tmp_path, monkeypatch):
    lab = cli.Sandbox("limactl", tmp_path, "campo-reference")
    monkeypatch.setattr(lab, "instance_status", lambda: "Running")
    monkeypatch.setattr(lab, "read", dict)

    def refuse(*args, **kwargs):
        raise subprocess.CalledProcessError(1, args)

    monkeypatch.setattr(lab, "guest", refuse)
    with pytest.raises(SystemExit) as exit_:
        lab.owner_task({"to": "Nobody", "title": "T", "body": "B"})
    assert exit_.value.code == 1
