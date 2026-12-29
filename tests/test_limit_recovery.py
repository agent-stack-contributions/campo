"""CAM-832: shared limit parsing and Board-gated native recovery."""

import json
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from control_plane.clients import paperclip as pc
from control_plane.clients.http import ClientError
from control_plane.routing import config as routing_config
from control_plane.routing import limits, pauses, recovery, router
from tests import test_routing_config as config_tests
from tests import test_routing_router as routing_tests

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
        if (
            path.startswith(f"/api/issues/{self.issue['id']}/comments/")
            and method == "DELETE"
        ):
            comment_id = path.rsplit("/", 1)[-1]
            self.comments = [
                row for row in self.comments if str(row.get("id")) != comment_id
            ]
            self.writes.append(("delete_comment", self.issue["id"], comment_id))
            return {}
        if path.endswith("/comments"):
            if body is None:
                return self.comments
            row = dict(body)
            row["id"] = f"comment-{len(self.comments) + 1}"
            self.comments.append(row)
            self.writes.append(("comment", self.issue["id"], row))
            return row
        if path == f"/api/issues/{self.issue['id']}":
            return self.issue
        raise AssertionError(path)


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
    assert len(desk.comments) == 2
    assert desk.comments[0]["resume"] is False
    assert desk.comments[1]["resume"] is True
    assert run["id"] in desk.comments[0]["body"]
    assert "already pushed" in desk.comments[0]["body"]
    assert "campo:limit-recovery" not in desk.comments[1]["body"]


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


def test_projected_hold_preserves_router_decision_and_writes() -> None:
    class PinnedDesk(RecoveryDesk):
        projected = False
        fallback_reads = 0

        def __call__(
            self, path: str, body: Any = None, method: str | None = None
        ) -> Any:
            if path.endswith("/execution"):
                return {
                    "runId": "run-limit",
                    "agentId": "agent-a",
                    "recoveryAction": None,
                    "execution": {},
                }
            if path.endswith("/recovery-actions"):
                self.fallback_reads += 1
                hold = {
                    "id": "action-1",
                    "cause": recovery.CAUSE,
                    "status": "active",
                    "evidence": {"runId": run_id},
                    "executionBlockerOnly": True,
                }
                return (
                    {"active": hold, "actions": [hold]}
                    if self.projected
                    else {"active": None, "actions": []}
                )
            if path.endswith("/recovery-actions/resolve"):
                # The row behind the blocker is already resolved.
                self.writes.append(("resolve", self.issue["id"], body))
                raise ClientError("POST", path, 404)
            return super().__call__(path, body, method)

    for run_id in ("run-limit", "other-run"):
        outcomes = []
        for projected in (False, True):
            issue = held_issue()
            issue["activeRecoveryAction"] = None
            issue["executionBlocker"] = {
                "cause": recovery.CAUSE,
                "recoveryActionId": "action-1",
                "runId": run_id,
            }
            desk = PinnedDesk(issue, [failed_run()])
            desk.projected = projected
            result = recovery.reconcile_limits(
                desk, desk.runs, [ready_agent()], NOW, reconciler=desk
            )
            outcomes.append((result, desk.writes))
        assert outcomes[0] == outcomes[1]
        if run_id == "run-limit":
            assert outcomes[0][0] == {"recovery:issue-1": "held:resolve-failed"}
            assert [op for op, _, _ in outcomes[0][1]] == [
                "comment",
                "resolve",
                "delete_comment",
            ]
        else:
            assert outcomes[0] == ({"recovery:issue-1": "held:other-blocker"}, [])

    run_id = "run-limit"
    for projected in (False, True):
        issue = held_issue()
        issue.pop("activeRecoveryAction")
        issue.pop("executionBlocker", None)
        desk = PinnedDesk(issue, [failed_run()])
        desk.projected = projected
        result = recovery.reconcile_limits(
            desk, desk.runs, [ready_agent()], NOW, reconciler=desk
        )
        assert desk.fallback_reads == 1
        assert desk.writes == []
        assert result == {"recovery:issue-1": "held:other-blocker"}
        assert recovery._hold_clear({"id": "issue-1"}, desk, run_id) is not projected


def test_recovery_config_defaults_and_off_switch(tmp_path):
    assert config_tests.parsed(tmp_path)["recovery"] is True
    result = config_tests.parsed(tmp_path, {**config_tests.BLOCK, "recovery": False})
    assert result["recovery"] is False


def test_recovery_config_rejects_a_non_boolean_switch(tmp_path):
    with pytest.raises(ValueError, match=r"routing.recovery must be true or false"):
        config_tests.parsed(tmp_path, {**config_tests.BLOCK, "recovery": "no"})


@pytest.mark.parametrize("owner", [True, False])
def test_paperclip_from_env_preserves_the_inner_owner_marking(monkeypatch, owner):
    def inner_call(*args, **kwargs):
        return {"ok": True}

    inner = pc._OwnerCaller(inner_call, owner=owner)
    monkeypatch.setenv("PAPERCLIP_API_URL", "http://paperclip.test")
    monkeypatch.setenv("PAPERCLIP_OWNER_EMAIL", "owner@example.test")
    monkeypatch.setenv("PAPERCLIP_OWNER_PASSWORD", "pw")
    monkeypatch.setattr(pc, "paperclip_owner", lambda *args, **kwargs: inner)

    call = pc.paperclip_from_env()

    assert isinstance(call, pc._OwnerCaller)
    assert call.board_owner is owner
    assert call("/api/companies") == {"ok": True}


def test_recovery_off_switch_flows_through_parsed_config(tmp_path, monkeypatch):
    names = ("a", "b", "c")
    catalog = {
        name: {"name": name, "port": 19439, "api_key_file": f"{name}.key"}
        for name in names
    }
    for name in names:
        (tmp_path / f"{name}.key").write_text("fixture")
    routing = routing_config.parse(
        {
            "enabled": True,
            "pools": {"engineer": {"models": list(names)}},
            "recovery": False,
        },
        catalog,
        {"lead"},
        tmp_path,
    )
    assert routing is not None
    run = routing_tests.limit_run("id-tarik")
    run["issueId"] = "issue-CAM-1"
    held = routing_tests.ticket(
        status="blocked",
        assigneeAgentId="id-tarik",
        executionRunId=run["id"],
        activeRecoveryAction={"id": "action-1"},
    )
    desk = routing_tests.Desk(routing_tests.TEAM, [held], [run])
    owner = pc._OwnerCaller(desk, owner=True)
    monkeypatch.setattr(pauses, "reconcile_pauses", lambda *args, **kwargs: {})
    seen = []
    real_reconcile = recovery.reconcile_limits

    def record_reconcile(*args, **kwargs):
        seen.append(kwargs.get("enabled"))
        return real_reconcile(*args, **kwargs)

    monkeypatch.setattr(recovery, "reconcile_limits", record_reconcile)
    assert (
        router.run(
            desk,
            router.Place("co", routing_tests.LEAD),
            routing,
            routing_tests.NOW,
            board_owner=owner,
        )
        == {}
    )
    assert seen == [False]
    assert desk.writes == []
    assert desk.issues["issue-CAM-1"]["activeRecoveryAction"] is not None
