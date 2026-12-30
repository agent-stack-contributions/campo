"""The read-only idle action never stops or restores sandbox services."""

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any, ClassVar
from unittest.mock import Mock

import pytest

from control_plane.sandbox import (
    cli,
    drain_guest,
    lifecycle,
    runner_memory,
    shutdown,
    update_idle,
    vm,
)


class PaperclipStub:
    runs: ClassVar[list[dict[str, Any]]] = []
    agents: ClassVar[list[dict[str, Any]]] = []
    project: ClassVar[dict[str, str]] = {"leadAgentId": "lead"}
    calls: ClassVar[list[str]] = []

    def __init__(self, port: int, deadline: float) -> None:
        del port
        self.deadline = deadline

    def call(self, path: str, body: dict[str, str] | None = None) -> object:
        del body
        self.calls.append(path)
        if path == "/api/auth/sign-in/email":
            return {}
        if path == "/api/instance/task-drain":
            return {"draining": False, "activeRuns": 0, "pendingWakes": 0}
        if path == "/api/companies":
            return [{"id": "company"}]
        if path == "/api/companies/company/live-runs":
            return self.runs
        if path == "/api/issues/finished":
            return {"status": "done"}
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


@pytest.fixture
def bundled(idle_guest, monkeypatch):
    password, resume, stop = idle_guest
    save_team(password)
    PaperclipStub.agents = [agent("lead", "Lead")]
    status: dict[str, Any] = {"draining": False, "activeRuns": 0, "pendingWakes": 0}
    polls = Mock(return_value=[])
    clock = SimpleNamespace(now=0.0)

    def sleep(seconds):
        clock.now += seconds

    class Api(PaperclipStub):
        def call(self, path, body=None, *, method=None):
            if path == "/api/instance/task-drain":
                if "drain" in status:
                    return status["drain"](body, method)
                if status.get("offline") or status.pop("timeout", False):
                    raise TimeoutError
                return status.copy()
            if path.endswith("/live-runs"):
                return polls()
            return super().call(path, body)

    def guest(*args, data, **options):
        script: dict[str, Any] = {"__name__": "guest"}
        exec(data, script)  # noqa: S102 -- run the exact script sent over Lima
        script.update(
            Paperclip=Api,
            timer_pass_running=lambda: False,
            containers=lambda _: ["server"],
            paperclip_port=lambda _: 1,
            time=SimpleNamespace(monotonic=lambda: clock.now, sleep=sleep),
            resume=resume,
            stop_services=stop,
        )
        try:
            script["main"](args[3], password, int(args[5]))
        except SystemExit as error:
            code = error.code if isinstance(error.code, int) else 1
            raise subprocess.CalledProcessError(
                code, args, stderr=str(error)
            ) from error

    lab = cli.Sandbox("limactl", password.parent, "campo-test")
    monkeypatch.setattr(lab, "guest", Mock(side_effect=guest))
    yield lab, polls, clock, status
    stop.assert_not_called()


def test_probe_waits_for_old_guest(bundled, capsys):
    lab, polls, clock, _ = bundled
    lab.drain_options = vm.DrainOptions(timeout=5)
    polls.side_effect = [[{"id": "busy"}], []]
    update_idle.probe(lab, "upgrade")
    assert 0 < clock.now < 5
    assert lab.guest.call_args.kwargs["timeout"] == 5 + update_idle.HOST_MARGIN_SECONDS
    assert "twice" in capsys.readouterr().out


@pytest.mark.parametrize("wait", [0, 5])
def test_busy_probe_refuses_at_deadline(bundled, idle_guest, wait):
    lab, polls, clock, _ = bundled
    lab.drain_options = vm.DrainOptions(timeout=wait)
    polls.return_value = [{"id": "busy"}]
    with pytest.raises(RuntimeError, match="left untouched"):
        update_idle.probe(lab, "model")
    assert clock.now == wait
    if not wait:
        polls.assert_called_once()
    idle_guest[1].assert_not_called()


@pytest.mark.parametrize("runs", [[], [{"id": "busy"}]])
def test_force_keeps_login_and_agent_check(bundled, capsys, runs):
    lab, polls, clock, _ = bundled
    lab.drain_options = vm.DrainOptions(force=True)
    polls.return_value = runs
    update_idle.probe(lab, "vault")
    assert "/api/auth/sign-in/email" in PaperclipStub.calls
    assert "/api/projects/project" in PaperclipStub.calls
    polls.assert_not_called()
    warning = capsys.readouterr().out
    assert "active work may be interrupted" in warning
    assert "queued runs" in warning
    assert "rollback" in warning
    assert not clock.now


@pytest.mark.parametrize("force", [True, False])
def test_paused_lead_refused_before_wait(bundled, force):
    lab, polls, clock, _ = bundled
    lab.drain_options = vm.DrainOptions(force=force)
    PaperclipStub.agents[0]["status"] = "paused"
    polls.return_value = [{"id": "busy"}]
    with pytest.raises(RuntimeError, match="status is paused"):
        update_idle.probe(lab, "packages")
    assert not clock.now


@pytest.mark.parametrize(
    ("flags", "pattern"),
    [
        ({"draining": True}, "end the drain or cancel"),
        ({"draining": True, "saved": "false"}, "end the drain or cancel"),
        ({"draining": 1, "saved": True}, "Could not confirm Paperclip drain status"),
    ],
)
def test_unsaved_queue_refused_without_wait(bundled, capsys, flags, pattern):
    lab, polls, clock, status = bundled
    status.update(flags)
    polls.return_value = [{"id": "held-job", "status": "queued"}]
    with pytest.raises(RuntimeError, match=pattern):
        update_idle.probe(lab, "upgrade")
    if "end the drain" in pattern:
        assert "held-job" in capsys.readouterr().out
    assert not clock.now


@pytest.mark.parametrize("counter", ["activeRuns", "pendingWakes"])
@pytest.mark.parametrize("capability", [{}, {"saved": False}])
def test_unsaved_full_queue_waits_for_drain_counter(bundled, counter, capability):
    lab, polls, clock, status = bundled
    lab.drain_options = vm.DrainOptions(timeout=5)
    status.update(draining=True, activeRuns=0, pendingWakes=0, **capability)
    status[counter] = 1

    def full_queue():
        status[counter] = 0  # The next drain status will be clear.
        return [{"id": str(i), "status": "queued"} for i in range(50)]

    polls.side_effect = full_queue
    with pytest.raises(RuntimeError, match="end the drain or cancel"):
        update_idle.probe(lab, "upgrade")
    assert polls.call_count == 2
    assert 0 < clock.now < 5
    assert not any("cancel" in path for path in PaperclipStub.calls)


@pytest.mark.parametrize("held", [False, True])
def test_hold_capable_probe_defers_to_hold(bundled, held):
    lab, polls, _, status = bundled
    status.update(draining=held, saved=held)
    update_idle.probe(lab, "upgrade")
    polls.assert_not_called()


@pytest.mark.parametrize("missing", ["offline", "activeRuns", "pendingWakes"])
def test_planned_drain_requires_counters_before_stopping(bundled, missing):
    lab, polls, _, status = bundled
    lab.drain_options = vm.DrainOptions(timeout=0)
    status.update(activeRuns=0, pendingWakes=0, offline=missing == "offline")
    if missing != "offline":
        del status[missing]
    polls.return_value = [
        {"id": str(i), "status": "queued", "issueId": "finished"} for i in range(50)
    ]
    with pytest.raises(RuntimeError, match="--drain-timeout"):
        shutdown.quiesce(lab)
    polls.assert_not_called()


def test_second_drain_catches_new_run(bundled):
    lab, polls, _, _ = bundled
    lab.drain_options = vm.DrainOptions(timeout=0)
    update_idle.probe(lab, "upgrade")
    polls.return_value = [{"id": "new"}]
    with pytest.raises(RuntimeError, match="--drain-timeout"):
        shutdown.quiesce(lab)
    assert polls.call_count == 2


@pytest.mark.parametrize("offline", [False, True])
@pytest.mark.parametrize("case", ["running", "timeout", "filtered", "wake"])
def test_lost_hold_capability_protects_runner(
    bundled, monkeypatch, real_hold, case, offline
):
    lab, polls, _, status = bundled
    lab.drain_options = vm.DrainOptions(timeout=60)
    status.update(saved=False, activeRuns=1, pendingWakes=0)
    polls.return_value = [{"id": "busy", "status": "running"}]
    if case == "timeout":
        polls.side_effect = TimeoutError
    elif case == "filtered":
        polls.return_value = [
            {"id": str(i), "status": "queued", "issueId": "finished"} for i in range(50)
        ]
    elif case == "wake":
        status.update(activeRuns=0, pendingWakes=1)
        polls.return_value = []
    retire = Mock()
    snapshot = Mock()
    monkeypatch.setattr(runner_memory, "retire", retire)
    monkeypatch.setattr(lifecycle, "snapshot_before_update", snapshot)

    update_idle.probe(lab, "upgrade")
    polls.assert_not_called()
    status.update(timeout=True, offline=offline)
    with pytest.raises(RuntimeError, match="Update refused"):
        lifecycle.stop_for_update(lab, {}, {"mode": "upgrade"}, retiring=True)
    if offline:
        polls.assert_not_called()
    else:
        polls.assert_called_once()
    retire.assert_not_called()
    snapshot.assert_not_called()
    assert [call.args[3] for call in lab.guest.call_args_list] == ["idle", "hold"]


@pytest.mark.parametrize("force", [False, True])
def test_hold_lost_during_readiness_refuses_retirement(
    bundled, monkeypatch, real_hold, force
):
    lab, polls, clock, status = bundled
    lab.drain_options = vm.DrainOptions(timeout=0, force=force)
    idle = {**status, "saved": False}
    held = {**idle, "draining": True, "saved": True}

    def drain_status(body, method):
        if method == "DELETE" or "/api/companies/company/agents" in PaperclipStub.calls:
            return idle
        return held if body or drain.call_count > 1 else idle

    drain = Mock(side_effect=drain_status)
    status["drain"] = drain
    retire = Mock()
    snapshot = Mock()
    monkeypatch.setattr(runner_memory, "retire", retire)
    monkeypatch.setattr(lifecycle, "snapshot_before_update", snapshot)

    with pytest.raises(RuntimeError, match="Update refused"):
        lifecycle.stop_for_update(lab, {}, {"mode": "upgrade"}, retiring=True)
    assert "/api/companies/company/agents" in PaperclipStub.calls
    drain.assert_called_with(None, "DELETE")
    assert clock.now == 0
    if force:
        polls.assert_not_called()
    retire.assert_not_called()
    snapshot.assert_not_called()


def test_lost_confirmed_hold_refuses_before_retirement(bundled, monkeypatch, real_hold):
    lab, _, _, status = bundled
    lab.drain_options = vm.DrainOptions(timeout=60)
    idle = {**status, "saved": False}
    held = {**idle, "draining": True, "saved": True}
    # Capability, POST, confirmation, lost hold on poll, guest and host release.
    drain = Mock(side_effect=[idle, held, held, idle, idle, idle])
    status["drain"] = drain
    retire = Mock()
    snapshot = Mock()
    monkeypatch.setattr(runner_memory, "retire", retire)
    monkeypatch.setattr(lifecycle, "snapshot_before_update", snapshot)

    with pytest.raises(RuntimeError, match="Update refused"):
        lifecycle.stop_for_update(lab, {}, {"mode": "upgrade"}, retiring=True)
    assert drain.call_count == 6
    drain.assert_called_with(None, "DELETE")
    retire.assert_not_called()
    snapshot.assert_not_called()
