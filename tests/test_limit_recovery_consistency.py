"""CAM-1377: limit-hold release under split reads, lost replies and retries."""

from collections.abc import Callable
from typing import Any

import pytest

from control_plane.clients.http import ClientError
from control_plane.routing import recovery
from tests.test_limit_recovery import (
    NOW,
    RecoveryDesk,
    failed_run,
    held_issue,
    ready_agent,
)

Change = Callable[[dict[str, Any]], Any]


class FaultyDesk(RecoveryDesk):
    """Change or fail chosen replies, counted from the first call to each route."""

    def __init__(self) -> None:
        super().__init__(held_issue(), [failed_run()])
        self.faults: dict[tuple[str, int], Any] = {}
        self.after_commit = False
        self.calls: dict[str, int] = {}

    def __call__(self, path: str, body: Any = None, method: str | None = None) -> Any:
        route = path.removeprefix("/api/issues/issue-1").strip("/") or "issue"
        if route == "comments" and body is not None:
            route = "receipt"
        self.calls[route] = self.calls.get(route, 0) + 1
        fault = self.faults.get((route, self.calls[route]))
        if isinstance(fault, Exception):
            if self.after_commit:
                super().__call__(path, body, method)
            raise fault
        reply = super().__call__(path, body, method)
        return fault(dict(reply)) if fault else reply

    def names(self) -> list[str]:
        return [name for name, _, _ in self.writes]


def reconcile(desk: RecoveryDesk) -> str:
    result = recovery.reconcile_limits(
        desk, desk.runs, [ready_agent()], NOW, reconciler=desk
    )
    return result["recovery:issue-1"]


RESOLVE = "recovery-actions/resolve"
UNREADABLE: list[Any] = [
    TimeoutError(),
    lambda _reply: [],
    lambda _reply: None,
    lambda _reply: {},
]


@pytest.mark.parametrize("fault", UNREADABLE)
@pytest.mark.parametrize("route", ["issue", "execution"])
@pytest.mark.parametrize(("read", "writes"), [(1, []), (2, ["comment"])])
def test_an_unreadable_reply_never_releases(
    route: str, read: int, writes: list[str], fault: Any
) -> None:
    desk = FaultyDesk()
    desk.faults[route, read] = fault
    assert reconcile(desk).startswith("held:")
    assert desk.names() == writes
    assert desk.issue["activeRecoveryAction"] is not None
    # A healthy pass finishes the job with the receipt it already has.
    assert reconcile(desk) == "released:mixed"
    assert desk.names() == ["comment", "resolve"]


@pytest.mark.parametrize("value", [[], "held", 1, False])
@pytest.mark.parametrize("key", ["activeRecoveryAction", "executionBlocker"])
def test_a_malformed_hold_is_not_an_absent_hold(key: str, value: Any) -> None:
    desk = FaultyDesk()
    desk.faults["issue", 1] = lambda issue: issue | {key: value}
    assert reconcile(desk) == "held:read-failed"
    assert desk.writes == []


@pytest.mark.parametrize("key", ["activeRecoveryAction", "executionBlocker"])
def test_a_missing_hold_field_is_not_an_absent_hold(key: str) -> None:
    desk = FaultyDesk()
    desk.faults["issue", 1] = lambda issue: {
        name: value for name, value in issue.items() if name != key
    }
    assert reconcile(desk) == "held:read-failed"
    assert desk.writes == []


@pytest.mark.parametrize("key", ["id", "actionId", "recoveryActionId"])
def test_an_action_and_blocker_must_name_the_same_target(key: str) -> None:
    desk = FaultyDesk()
    blocker = {"cause": recovery.CAUSE, "runId": "run-limit", "id": "action-1"}
    desk.issue["executionBlocker"] = blocker | {key: "action-2"}
    assert reconcile(desk) == "held:read-failed"
    assert desk.writes == []


SPLIT: list[tuple[str, Change, str]] = [
    ("issue", lambda r: r | {"assigneeUserId": "owner"}, "held:live-or-owner"),
    ("issue", lambda r: r | {"activeRun": {"id": "run-2"}}, "held:live-or-owner"),
    ("issue", lambda r: r | {"assigneeAgentId": "agent-b"}, "held:reassigned"),
    ("issue", lambda r: r | {"executionRunId": "run-2"}, "held:newer-run"),
    ("issue", lambda r: r | {"status": "done"}, "held:issue-state"),
    ("execution", lambda r: r | {"runId": "run-2"}, "held:newer-run"),
    ("execution", lambda r: r | {"recoveryAction": None}, "held:read-failed"),
    ("execution", lambda r: r | {"recoveryAction": {"id": "x"}}, "held:read-failed"),
]


@pytest.mark.parametrize(("route", "change", "outcome"), SPLIT)
@pytest.mark.parametrize(("read", "writes"), [(1, []), (2, ["comment"])])
def test_a_change_between_reads_stops_the_release(
    route: str, change: Change, outcome: str, read: int, writes: list[str]
) -> None:
    desk = FaultyDesk()
    desk.faults[route, read] = change
    assert reconcile(desk) == outcome
    assert desk.names() == writes


@pytest.mark.parametrize(
    "change",
    [
        {"status": "escalated"},
        {"status": "resolved"},
        {"cause": "other_cause"},
        {"cause": None},
        {"runId": "run-2"},
        {"evidence": {"runId": "run-2"}},
        {"evidence": {"runId": "run-limit", "sourceRunId": "run-2"}},
        {"evidence": None},
    ],
)
@pytest.mark.parametrize(("read", "writes"), [(1, []), (2, ["comment"])])
def test_the_same_action_id_with_other_details_is_not_agreement(
    read: int, writes: list[str], change: dict[str, Any]
) -> None:
    desk = FaultyDesk()
    desk.faults["execution", read] = lambda reply: (
        reply | {"recoveryAction": reply["recoveryAction"] | change}
    )
    assert reconcile(desk) == "held:read-failed"
    assert desk.names() == writes
    assert desk.issue["activeRecoveryAction"] is not None


@pytest.mark.parametrize(
    ("current", "blocker", "outcome"),
    [
        ({}, {}, "held:settled-by-paperclip"),
        ({"id": "action-2"}, {}, "held:read-failed"),
        ({"status": "active"}, {}, "held:read-failed"),
        # A blocker that still names a target must not pass as a settled one.
        ({}, {"id": "action-1"}, "held:read-failed"),
    ],
)
def test_a_closed_action_explains_only_its_own_settled_hold(
    current: dict[str, Any], blocker: dict[str, Any], outcome: str
) -> None:
    desk = FaultyDesk()
    closed = desk.issue["activeRecoveryAction"] | {"status": "resolved"} | current
    desk.issue["activeRecoveryAction"] = None
    desk.issue["executionBlocker"] = {
        "cause": recovery.CAUSE,
        "recoveryActionId": "action-1",
        "runId": "run-limit",
    } | blocker
    desk.faults["execution", 1] = lambda reply: reply | {"recoveryAction": closed}
    assert reconcile(desk) == outcome
    assert desk.writes == []


@pytest.mark.parametrize("error", [TimeoutError(), ClientError("POST", "/x", 502)])
def test_a_reply_lost_after_the_release_is_not_repeated(error: Exception) -> None:
    desk = FaultyDesk()
    desk.after_commit = True
    desk.faults[RESOLVE, 1] = error
    assert reconcile(desk) == "unknown:resolve-reply-lost"
    assert len(desk.comments) == 1
    assert reconcile(desk) == "no-hold"
    assert desk.names() == ["comment", "resolve"]


@pytest.mark.parametrize("status", [None, 502, 409, 403])
def test_a_release_that_never_landed_is_retried(status: int | None) -> None:
    desk = FaultyDesk()
    desk.faults[RESOLVE, 1] = ClientError("POST", "/x", status)
    assert reconcile(desk) != "released:mixed"
    assert desk.issue["activeRecoveryAction"] is not None
    assert reconcile(desk) == "released:mixed"
    # One receipt covers both attempts.
    assert desk.names() == ["comment", "resolve"]


def test_a_receipt_whose_reply_was_lost_is_not_duplicated() -> None:
    desk = FaultyDesk()
    desk.after_commit = True
    desk.faults["receipt", 1] = TimeoutError()
    assert reconcile(desk) == "held:comment-failed"
    assert reconcile(desk) == "released:mixed"
    assert desk.names() == ["comment", "resolve"]


@pytest.mark.parametrize(
    "reply", [None, {}, {"recoveryAction": {"evidence": {}}}, {"recoveryAction": None}]
)
def test_a_success_status_without_the_stored_outcome_is_not_a_release(
    reply: Any,
) -> None:
    desk = FaultyDesk()
    desk.faults[RESOLVE, 1] = lambda _reply: reply
    assert reconcile(desk) == "unknown:release-unconfirmed"


@pytest.mark.parametrize(
    ("action", "stored"),
    [
        ({"id": "action-999"}, {}),
        ({"id": None}, {}),
        ({}, {"runId": "run-2"}),
        ({}, {"providerStopped": False}),
        ({}, {"actionOutcome": "completed"}),
        ({}, {"actionOutcome": "completed", "providerStopped": False}),
    ],
)
def test_a_reply_about_another_release_is_not_a_release(
    action: dict[str, Any], stored: dict[str, Any]
) -> None:
    desk = FaultyDesk()

    def differ(reply: dict[str, Any]) -> dict[str, Any]:
        found = reply["recoveryAction"]
        outcome = found["evidence"]["executionReconciliation"] | stored
        evidence = found["evidence"] | {"executionReconciliation": outcome}
        return {"recoveryAction": found | {"evidence": evidence} | action}

    desk.faults[RESOLVE, 1] = differ
    assert reconcile(desk) == "unknown:release-unconfirmed"


def test_the_fields_paperclip_adds_to_a_stored_release_are_accepted() -> None:
    desk = FaultyDesk()

    def stamped(reply: dict[str, Any]) -> dict[str, Any]:
        evidence = reply["recoveryAction"]["evidence"]
        evidence["executionReconciliation"] = evidence["executionReconciliation"] | {
            "actorId": "owner",
            "recordedAt": "2026-12-09T08:00:00.000Z",
        }
        return reply

    desk.faults[RESOLVE, 1] = stamped
    assert reconcile(desk) == "released:mixed"


def test_a_second_router_keeps_the_shared_receipt() -> None:
    """Router B releases the hold while router A is about to resolve it."""
    desk = FaultyDesk()
    others: list[str] = []

    def release_first(reply: dict[str, Any]) -> dict[str, Any]:
        others.append(reconcile(desk))
        return reply

    # A has read the hold twice; B completes before A sends its resolve.
    desk.faults["execution", 2] = release_first
    reconcile(desk)
    assert others == ["released:mixed"]
    assert len(desk.comments) == 1
    assert reconcile(desk) == "no-hold"


@pytest.mark.parametrize("rows", [None, {}, ["text"]])
def test_malformed_release_history_keeps_the_hold(rows: Any) -> None:
    class HistoryDesk(FaultyDesk):
        def __call__(
            self, path: str, body: Any = None, method: str | None = None
        ) -> Any:
            if path.endswith("/comments") and body is None:
                return rows
            return super().__call__(path, body, method)

    desk = HistoryDesk()
    assert reconcile(desk) == "held:history-unknown"
    assert desk.writes == []


@pytest.mark.parametrize("status", ["backlog", "in_progress", "blocked", "done"])
def test_the_restored_status_is_one_paperclip_accepts(status: str) -> None:
    desk = FaultyDesk()
    desk.issue["activeRecoveryAction"]["evidence"]["sourceIssueStatus"] = status
    assert reconcile(desk) == "released:mixed"
    assert desk.writes[-1][2]["sourceIssueStatus"] == "todo"
