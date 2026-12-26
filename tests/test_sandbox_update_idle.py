"""The read-only idle action never stops or restores sandbox services."""

import json
import subprocess
from pathlib import Path
from typing import Any, ClassVar
from unittest.mock import Mock

import pytest

from control_plane.sandbox import (
    cli,
    drain_guest,
    lifecycle,
    runner_memory,
    runner_vm,
    tool_preflight,
    update_idle,
    vault,
)


class PaperclipStub:
    runs: ClassVar[list[dict[str, Any]]] = []
    agents: ClassVar[list[dict[str, Any]]] = []
    project: ClassVar[dict[str, str]] = {"leadAgentId": "lead"}
    calls: ClassVar[list[str]] = []

    def __init__(self, port: int, deadline: float) -> None:
        del port, deadline

    def call(self, path: str, body: dict[str, str] | None = None) -> object:
        del body
        self.calls.append(path)
        if path == "/api/auth/sign-in/email":
            return {}
        if path == "/api/companies":
            return [{"id": "company"}]
        if path == "/api/companies/company/live-runs":
            return self.runs
        if path == "/api/projects/project":
            return self.project
        if path == "/api/companies/company/agents":
            return self.agents
        if path.startswith("/api/agents/"):
            agent_id = path.rsplit("/", 1)[-1]
            return next(
                (agent for agent in self.agents if agent.get("id") == agent_id), {}
            )
        raise AssertionError(path)


@pytest.fixture
def idle_guest(tmp_path, monkeypatch):
    password = tmp_path / "paperclip-password"
    password.write_text("fixture-password\n")
    PaperclipStub.runs = []
    PaperclipStub.agents = []
    PaperclipStub.project = {"leadAgentId": "lead"}
    PaperclipStub.calls = []
    monkeypatch.setattr(drain_guest, "DOCKER_BIN", Path(__file__))
    monkeypatch.setattr(drain_guest, "Paperclip", PaperclipStub)
    monkeypatch.setattr(drain_guest, "containers", lambda service: ["server"])
    monkeypatch.setattr(drain_guest, "paperclip_port", lambda server: 12345)
    resume = Mock()
    stop = Mock()
    monkeypatch.setattr(drain_guest, "resume", resume)
    monkeypatch.setattr(drain_guest, "stop_services", stop)
    return password, resume, stop


def test_idle_refuses_a_live_run_without_touching_services(idle_guest):
    password, resume, stop = idle_guest
    PaperclipStub.runs = [{"id": "run-1"}]

    with pytest.raises(SystemExit, match="did not drain"):
        drain_guest.main("idle", password, 0)

    resume.assert_not_called()
    stop.assert_not_called()


def test_idle_passes_without_stopping_or_restoring_services(idle_guest):
    password, resume, stop = idle_guest
    PaperclipStub.runs = []

    drain_guest.main("idle", password, 0)

    resume.assert_not_called()
    stop.assert_not_called()


def save_team(password: Path, *, board: bool = False) -> None:
    team = password.parent / "team"
    team.mkdir()
    (team / "hermes-profile-policy.json").write_text(
        json.dumps({"companyId": "company", "projectId": "project"})
    )
    if board:
        (password.parent / "board-enabled").touch()


def agent(  # noqa: PLR0913 -- explicit agent states in the fixture
    agent_id: str,
    name: str,
    *,
    status: str = "idle",
    lifecycle_state: str = "ready",
    identity: str | None = None,
    resumes_at: str | None = None,
) -> dict[str, Any]:
    metadata: dict[str, str] = {}
    if identity:
        metadata["campoIdentity"] = identity
    if resumes_at:
        metadata["campoResumesAt"] = resumes_at
    return {
        "id": agent_id,
        "name": name,
        "status": status,
        "lifecycleState": lifecycle_state,
        "metadata": metadata,
    }


def test_idle_refuses_a_paused_lead_without_touching_services(idle_guest):
    password, resume, stop = idle_guest
    save_team(password, board=True)
    PaperclipStub.agents = [
        agent(
            "lead",
            "Chief of Staff",
            status="paused",
            resumes_at="2026-12-26T15:00:00Z",
        ),
        agent("secretary", "Board Secretary", identity="board-secretary"),
    ]

    with pytest.raises(SystemExit) as failure:
        drain_guest.main("idle", password, 0)

    message = str(failure.value)
    assert "Chief of Staff" in message
    assert "status is paused" in message
    assert "2026-12-26T15:00:00Z" in message
    resume.assert_not_called()
    stop.assert_not_called()


def test_idle_refuses_a_paused_board_secretary(idle_guest):
    password, resume, stop = idle_guest
    save_team(password, board=True)
    PaperclipStub.agents = [
        agent("lead", "Chief of Staff"),
        agent(
            "secretary",
            "Board Secretary",
            status="paused",
            identity="board-secretary",
            resumes_at="2026-12-26T16:00:00Z",
        ),
    ]

    with pytest.raises(SystemExit) as failure:
        drain_guest.main("idle", password, 0)

    message = str(failure.value)
    assert "Board Secretary" in message
    assert "status is paused" in message
    assert "2026-12-26T16:00:00Z" in message
    resume.assert_not_called()
    stop.assert_not_called()


def test_idle_skips_a_paused_secretary_when_the_board_is_off(idle_guest):
    password, resume, stop = idle_guest
    save_team(password)
    PaperclipStub.agents = [
        agent("lead", "Chief of Staff"),
        agent(
            "secretary",
            "Board Secretary",
            status="paused",
            identity="board-secretary",
        ),
    ]

    drain_guest.main("idle", password, 0)

    resume.assert_not_called()
    stop.assert_not_called()


def test_idle_allows_agent_error_status_when_lifecycle_is_ready(idle_guest):
    password, resume, stop = idle_guest
    save_team(password, board=True)
    PaperclipStub.agents = [
        agent("lead", "Chief of Staff", status="error"),
        agent(
            "secretary",
            "Board Secretary",
            status="error",
            identity="board-secretary",
        ),
    ]

    drain_guest.main("idle", password, 0)

    resume.assert_not_called()
    stop.assert_not_called()


def test_idle_refuses_a_non_ready_lead_even_without_paused_status(idle_guest):
    password, resume, stop = idle_guest
    save_team(password)
    PaperclipStub.agents = [agent("lead", "Chief of Staff", lifecycle_state="paused")]

    with pytest.raises(SystemExit, match="lifecycleState is paused"):
        drain_guest.main("idle", password, 0)

    resume.assert_not_called()
    stop.assert_not_called()


@pytest.mark.parametrize(
    ("role", "resume_time"),
    [
        ("Chief of Staff", "2026-12-26T15:00:00Z"),
        ("Board Secretary", "2026-12-26T16:00:00Z"),
    ],
)
def test_update_refusal_precedes_runner_and_snapshot_changes(
    tmp_path, monkeypatch, role, resume_time
):
    lab = cli.Sandbox("limactl", tmp_path, "campo-test")
    lab.state.write_text(json.dumps({"instance_id": "abc"}))
    destroy = Mock()
    snapshot = Mock()
    monkeypatch.setattr(lifecycle, "sandbox_settings", lambda _lab, _file: {})
    monkeypatch.setattr(vault, "require_mounts", lambda *_args: None)
    monkeypatch.setattr(tool_preflight, "check", lambda _desired: {})
    monkeypatch.setattr(
        lifecycle, "operation", lambda _lab, _desired: ("upgrade", {"revision": "new"})
    )
    monkeypatch.setattr(
        lifecycle,
        "pending_target",
        lambda _lab, _mode, proposed, _desired: dict(proposed),
    )
    monkeypatch.setattr(lab, "validate_revision", lambda _revision: None)
    monkeypatch.setattr(lab, "release_source", lambda _revision: "/source")
    monkeypatch.setattr(lifecycle, "preflight_models", lambda _target: {})
    monkeypatch.setattr(runner_vm, "exists", lambda _lab: True)
    monkeypatch.setattr(runner_memory, "require", lambda *_args: None)
    monkeypatch.setattr(runner_vm, "destroy", destroy)
    monkeypatch.setattr(lifecycle, "snapshot_before_update", snapshot)

    def refuse(*_args, **_kwargs):
        raise subprocess.CalledProcessError(
            1,
            "drain_guest",
            stderr=(
                f"{role} is not active for the update: status is paused; "
                f"known resume time: {resume_time}\n"
            ).encode(),
        )

    monkeypatch.setattr(update_idle, "run_guest", refuse)

    with pytest.raises(RuntimeError) as failure:
        lifecycle.apply(lab, tmp_path / "sandbox.yml")

    message = str(failure.value)
    assert role in message
    assert "status is paused" in message
    assert resume_time in message
    destroy.assert_not_called()
    snapshot.assert_not_called()
