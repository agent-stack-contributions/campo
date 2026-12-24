"""CAM-832: shared limit parsing and Board-gated native recovery."""

import json
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from control_plane.clients.http import ClientError
from control_plane.routing import limits, pauses, recovery

NOW = datetime(2026, 12, 9, 8, 0, tzinfo=UTC)
FAILURE = datetime(2026, 12, 9, 4, 51, tzinfo=UTC)
WALL = "HTTP 429: session limit; resets 7:50am (UTC)"


def stamp(value: datetime) -> str:
    return value.isoformat().replace("+00:00", "Z")


def structured(seconds: int) -> str:
    return "HTTP 429: " + json.dumps(
        {"error": {"type": "usage_limit_reached", "resets_at": seconds}}
    )


def failed_run(
    ident: str = "run-limit",
    *,
    issue: str = "issue-1",
    agent: str = "agent-a",
    error: str = WALL,
    finished: datetime = FAILURE,
) -> dict[str, Any]:
    return {
        "id": ident,
        "agentId": agent,
        "issueId": issue,
        "status": "failed",
        "errorCode": limits.GATEWAY_FAILED,
        "error": error,
        "startedAt": stamp(finished - timedelta(seconds=30)),
        "finishedAt": stamp(finished),
        "createdAt": stamp(finished - timedelta(seconds=30)),
    }


def ready_agent() -> dict[str, Any]:
    return {
        "id": "agent-a",
        "status": "idle",
        "pausedAt": None,
        "lifecycleState": "active",
        "metadata": {"campoModel": "m1"},
    }


def held_issue(run_id: str = "run-limit") -> dict[str, Any]:
    return {
        "id": "issue-1",
        "identifier": "CAM-1",
        "status": "blocked",
        "assigneeAgentId": "agent-a",
        "activeRun": None,
        "executionRunId": run_id,
        "activeRecoveryAction": {
            "id": "action-1",
            "cause": recovery.CAUSE,
            "status": "active",
            "evidence": {"runId": run_id, "sourceIssueStatus": "todo"},
        },
        "executionBlocker": None,
    }


class PauseDesk:
    def __init__(self, agent: dict[str, Any]) -> None:
        self.agent = agent
        self.writes: list[tuple[str, str]] = []

    def __call__(self, path: str, body: Any = None, method: str | None = None) -> Any:
        del body
        if path.endswith("/pause") and method == "POST":
            self.writes.append(("pause", self.agent["id"]))
            self.agent["status"] = "paused"
            self.agent["pausedAt"] = stamp(NOW)
            return {}
        if path.endswith("/resume") and method == "POST":
            self.writes.append(("resume", self.agent["id"]))
            self.agent["status"] = "idle"
            self.agent["pausedAt"] = None
            return {}
        if path == f"/api/agents/{self.agent['id']}" and method == "PATCH":
            # The caller's metadata patch is handled by the small wrapper below.
            return self.agent
        return self.agent


class MetadataPauseDesk(PauseDesk):
    def __call__(self, path: str, body: Any = None, method: str | None = None) -> Any:
        if method == "PATCH" and path == f"/api/agents/{self.agent['id']}":
            self.agent["metadata"] = body["metadata"]
            self.writes.append(("metadata", self.agent["id"]))
            return self.agent
        return super().__call__(path, body, method)


class RecoveryDesk:
    """Small native Paperclip double; it records every mutation."""

    def __init__(self, issue: dict[str, Any], runs: list[dict[str, Any]]) -> None:
        self.issue = issue
        self.runs = runs
        self.board_owner = True
        self.comments: list[dict[str, Any]] = []
        self.writes: list[tuple[str, str, Any]] = []
        self.deny = False

    def __call__(self, path: str, body: Any = None, method: str | None = None) -> Any:
        if path.endswith("/execution"):
            return {
                key: self.issue.get(key)
                for key in (
                    "activeRecoveryAction",
                    "executionBlocker",
                    "activeRun",
                    "executionRunId",
                    "assigneeAgentId",
                    "assigneeUserId",
                    "status",
                )
            }
        if path.endswith("/recovery-actions") and method is None:
            return {"active": self.issue.get("activeRecoveryAction")}
        if path.endswith("/recovery-actions/resolve") and method == "POST":
            self.writes.append(("resolve", self.issue["id"], body))
            if self.deny:
                raise ClientError("POST", path, 403)
            self.issue["activeRecoveryAction"] = None
            self.issue["executionBlocker"] = None
            self.issue["executionRunId"] = None
            self.issue["status"] = body["sourceIssueStatus"]
            return {}
        if path.endswith("/comments"):
            if body is None:
                return self.comments
            self.comments.append(body)
            self.writes.append(("comment", self.issue["id"], body))
            return body
        if path == f"/api/issues/{self.issue['id']}":
            return self.issue
        raise AssertionError(path)


def test_run_and_agent_use_the_same_wall_clock_parser() -> None:
    run = failed_run()
    agent = ready_agent()
    agent.update(
        status="error",
        errorReason=WALL,
        errorAt=stamp(FAILURE),
        lastRun={"id": run["id"], "issueId": run["issueId"]},
    )
    from_run = limits.classify_run(run)
    from_agent = limits.classify_agent(agent)
    assert from_run is not None
    assert from_agent is not None
    assert from_run.kind == from_agent.kind == limits.PROVIDER_429
    assert (
        from_run.reset == from_agent.reset == datetime(2026, 12, 9, 7, 50, tzinfo=UTC)
    )
    assert from_agent.source_run_id == run["id"]
    assert from_agent.issue_id == run["issueId"]


@pytest.mark.parametrize("multiplier", [1, 1000])
def test_structured_seconds_and_milliseconds_have_one_reset(multiplier: int) -> None:
    reset = int(datetime(2026, 12, 9, 7, 50, tzinfo=UTC).timestamp()) * multiplier
    hit = limits.classify_run(failed_run(error=structured(reset)))
    assert hit is not None
    assert hit.reset == datetime(2026, 12, 9, 7, 50, tzinfo=UTC)


def test_past_reset_pauses_then_resumes_without_leaving_metadata() -> None:
    reset = int((NOW - timedelta(minutes=10)).timestamp())
    agent = ready_agent()
    agent.update(status="error", errorReason=structured(reset), errorAt=stamp(FAILURE))
    desk = MetadataPauseDesk(agent)
    first = pauses.reconcile_pauses(desk, [agent], NOW)
    assert first == {"agent-a": "paused"}
    assert desk.agent["status"] == "paused"
    second = pauses.reconcile_pauses(desk, [agent], NOW)
    assert second == {"agent-a": "resumed"}
    assert desk.agent["status"] == "idle"
    assert pauses.pause_reason(desk.agent) == ""
    assert [kind for kind, _ in desk.writes if kind in {"pause", "resume"}] == [
        "pause",
        "resume",
    ]


def test_recovery_releases_only_the_latest_limit_run_as_mixed() -> None:
    run = failed_run()
    run["pushes"] = [{"branch": "cam-1", "at": stamp(FAILURE)}]
    issue = held_issue()
    desk = RecoveryDesk(issue, [run])
    result = recovery.reconcile_limits(
        desk, [run], [ready_agent()], NOW, reconciler=desk
    )
    assert result == {"recovery:issue-1": "released:mixed"}
    resolve = next(row for row in desk.writes if row[0] == "resolve")
    payload = resolve[2]
    reconciliation = payload["executionReconciliation"]
    assert payload["outcome"] == "restored"
    assert payload["sourceIssueStatus"] == "todo"
    assert reconciliation["runId"] == run["id"]
    assert reconciliation["providerStopped"] is True
    assert reconciliation["actionOutcome"] == "mixed"
    assert "push" in reconciliation["outcomeEvidence"]
    assert "comment" in reconciliation["outcomeEvidence"]
    assert "branch" in reconciliation["outcomeEvidence"]
    assert reconciliation["actionOutcome"] != "completed"
    assert issue["status"] == "todo"
    assert issue["activeRecoveryAction"] is None
    assert len(desk.comments) == 1
    assert desk.comments[0]["resume"] is True
    assert run["id"] in desk.comments[0]["body"]
    assert "already pushed" in desk.comments[0]["body"]


def test_a_newer_run_leaves_the_old_limit_hold_untouched() -> None:
    old = failed_run()
    new = failed_run(
        "run-new", error="connection dropped", finished=FAILURE + timedelta(minutes=5)
    )
    new["errorCode"] = "connection_failed"
    issue = held_issue(old["id"])
    desk = RecoveryDesk(issue, [old, new])
    result = recovery.reconcile_limits(
        desk, [old, new], [ready_agent()], NOW, reconciler=desk
    )
    assert result == {"recovery:issue-1": "held:newer-run"}
    assert desk.writes == []
    assert issue["activeRecoveryAction"] is not None


def test_no_owner_credential_means_the_task_stays_held() -> None:
    run = failed_run()
    issue = held_issue()
    desk = RecoveryDesk(issue, [run])
    result = recovery.reconcile_limits(desk, [run], [ready_agent()], NOW)
    assert result == {"recovery:issue-1": "held:no-board-owner"}
    assert desk.writes == []
    assert issue["activeRecoveryAction"] is not None


def test_board_denial_leaves_the_hold_intact() -> None:
    run = failed_run()
    issue = held_issue()
    desk = RecoveryDesk(issue, [run])
    desk.deny = True
    owner = desk
    owner.board_owner = True
    result = recovery.reconcile_limits(
        desk, [run], [ready_agent()], NOW, reconciler=owner
    )
    assert result == {"recovery:issue-1": "held:board-only"}
    assert issue["activeRecoveryAction"] is not None
    assert not desk.comments


def test_execution_blocker_only_hold_is_resolved_with_its_action_id() -> None:
    run = failed_run()
    issue = held_issue()
    issue["activeRecoveryAction"] = None
    issue["executionBlocker"] = {
        "id": "blocker-1",
        "cause": recovery.CAUSE,
        "status": "active",
        "runId": run["id"],
        "sourceIssueStatus": "todo",
    }
    desk = RecoveryDesk(issue, [run])
    result = recovery.reconcile_limits(
        desk, [run], [ready_agent()], NOW, reconciler=desk
    )
    assert result == {"recovery:issue-1": "released:mixed"}
    resolve = next(row for row in desk.writes if row[0] == "resolve")
    assert resolve[2]["actionId"] == "blocker-1"


def test_agent_credential_is_not_an_owner_fallback() -> None:
    run = failed_run()
    issue = held_issue()
    desk = RecoveryDesk(issue, [run])

    def agent_key(path: str, body: Any = None, method: str | None = None) -> Any:
        return desk(path, body, method)

    agent_key.board_owner = False  # type: ignore[attr-defined]
    result = recovery.reconcile_limits(
        desk, [run], [ready_agent()], NOW, reconciler=agent_key
    )
    assert result == {"recovery:issue-1": "held:no-board-owner"}
    assert desk.writes == []


def test_non_limit_failure_does_not_release_a_hold() -> None:
    run = failed_run(error="HTTP 401: authentication failed")
    issue = held_issue()
    desk = RecoveryDesk(issue, [run])
    result = recovery.reconcile_limits(
        desk, [run], [ready_agent()], NOW, reconciler=desk
    )
    assert result == {}
    assert desk.writes == []
    assert issue["activeRecoveryAction"] is not None


def test_run_aware_stale_metadata_is_repaired() -> None:
    agent = ready_agent()
    agent["metadata"][pauses.PAUSE_REASON] = pauses.MODEL_UNAVAILABLE
    agent["metadata"][pauses.RESUMES_AT] = stamp(NOW - timedelta(hours=1))
    desk = MetadataPauseDesk(agent)
    pauses.reconcile_pauses(desk, [agent], NOW, runs=[])
    assert pauses.pause_reason(agent) == ""
    assert pauses.RESUMES_AT not in agent["metadata"]
    assert ("metadata", "agent-a") in desk.writes


def test_future_pause_is_not_resumed_early() -> None:
    agent = ready_agent()
    agent.update(
        status="paused",
        pausedAt=stamp(NOW),
        metadata={
            pauses.PAUSE_REASON: pauses.QUOTA,
            pauses.RESUMES_AT: stamp(NOW + timedelta(hours=1)),
        },
    )
    desk = MetadataPauseDesk(agent)
    assert pauses.reconcile_pauses(desk, [agent], NOW, runs=[]) == {}
    assert desk.agent["status"] == "paused"
    assert not [kind for kind, _ in desk.writes if kind == "resume"]


def test_http_402_stays_a_credit_hold_even_with_a_structured_payload() -> None:
    text = "HTTP 402: " + json.dumps(
        {"error": {"type": "usage_limit_reached", "resets_at": 1797653303}}
    )
    hit = limits.classify_run(failed_run(error=text))
    assert hit is not None
    assert hit.kind == limits.CREDIT_402
    result = recovery.reconcile_limits(
        RecoveryDesk(held_issue(), [failed_run(error=text)]),
        [failed_run(error=text)],
        [ready_agent()],
        NOW,
    )
    assert result == {}


def test_escalated_owner_decision_is_not_automatically_released() -> None:
    run = failed_run()
    issue = held_issue()
    issue["activeRecoveryAction"]["status"] = "escalated"
    desk = RecoveryDesk(issue, [run])
    result = recovery.reconcile_limits(
        desk, [run], [ready_agent()], NOW, reconciler=desk
    )
    assert result == {"recovery:issue-1": "held:other-blocker"}
    assert desk.writes == []
    assert issue["activeRecoveryAction"] is not None
