"""Activity-based recovery and uncertain-outcome fault injection."""

from typing import Any

import pytest

from control_plane.routing import intents, router
from tests import test_agent_availability as availability_tests
from tests import test_routing_router as router_tests
from tests.routing_activity import ActivityDesk
from tests.test_routing_recovery import (
    final_rows,
    intent_rows,
    patches,
    rows,
    set_comment,
)


def seed_intent(desk: Any, seq: int, target: str, previous: str) -> None:
    marker = intents.marker("CAM-1", seq, target, previous)
    desk.comment(
        "issue-CAM-1",
        {"body": f"recorded routing intent\n\n<!-- {marker} -->"},
    )


def test_later_pass_retries_intent_when_process_stopped_before_patch() -> None:
    desk = ActivityDesk(router_tests.TEAM, [router_tests.ticket()])
    seed_intent(desk, 1, "id-tarik", "")

    assert router_tests.go(desk) == {"routing:CAM-1": "routed to tarik"}
    assert desk.issues["issue-CAM-1"]["assigneeAgentId"] == "id-tarik"
    assert len(intent_rows(desk)) == 1
    assert len(patches(desk)) == 1
    assert final_rows(desk)[-1]["body"].endswith("<!-- campo:routing:CAM-1:tarik:1 -->")


def test_later_pass_retries_reroute_intent_when_process_stopped_before_patch() -> None:
    desk = ActivityDesk(router_tests.TEAM, [router_tests.ticket()])
    assert router_tests.go(desk) == {"routing:CAM-1": "routed to tarik"}
    desk.runs = [router_tests.limit_run("id-tarik")]
    seed_intent(desk, 2, "id-nia", "id-tarik")

    assert router_tests.go(desk) == {"routing:CAM-1": "routed to nia"}
    assert desk.issues["issue-CAM-1"]["assigneeAgentId"] == "id-nia"
    assert len(intent_rows(desk)) == 2
    assert len(patches(desk)) == 2
    assert final_rows(desk)[-1]["body"].endswith("<!-- campo:routing:CAM-1:nia:2 -->")


@pytest.mark.parametrize("reroute", [False, True])
def test_later_pass_recovers_failed_patch_when_abort_write_is_lost(
    reroute: bool,
) -> None:
    desk = ActivityDesk(router_tests.TEAM, [router_tests.ticket()])
    if reroute:
        assert router_tests.go(desk) == {"routing:CAM-1": "routed to tarik"}
        desk.runs = [router_tests.limit_run("id-tarik")]
    real_call = desk.__call__
    real_comment = desk.comment

    def failed_patch(path: str, body: Any = None, method: Any = None) -> Any:
        if method == "PATCH" and path.endswith("issue-CAM-1"):
            raise RuntimeError("PATCH failed before storage")
        return real_call(path, body, method)

    def lost_abort(issue: str, body: Any) -> Any:
        if body is not None and "campo:routing-abort:" in body["body"]:
            raise TimeoutError("abort failed before storage")
        return real_comment(issue, body)

    set_comment(desk, lost_abort)
    first = router.run(
        failed_patch,
        router.Place("co", router_tests.LEAD),
        router_tests.ROUTING,
        router_tests.NOW,
    )
    assert first["routing:CAM-1"].startswith("failed")
    assert not any("campo:routing-abort:" in row["body"] for row in rows(desk))

    set_comment(desk, real_comment)
    target = "nia" if reroute else "tarik"
    seq = 2 if reroute else 1
    assert router_tests.go(desk) == {"routing:CAM-1": f"routed to {target}"}
    assert desk.issues["issue-CAM-1"]["assigneeAgentId"] == f"id-{target}"
    assert len(intent_rows(desk)) == seq
    assert final_rows(desk)[-1]["body"].endswith(
        f"<!-- campo:routing:CAM-1:{target}:{seq} -->"
    )


@pytest.mark.parametrize("reroute", [False, True])
def test_outage_from_patch_on_recovers_on_next_healthy_pass(reroute: bool) -> None:
    desk = ActivityDesk(router_tests.TEAM, [router_tests.ticket()])
    if reroute:
        assert router_tests.go(desk) == {"routing:CAM-1": "routed to tarik"}
        desk.runs = [router_tests.limit_run("id-tarik")]
    real_call = desk.__call__
    down = False

    def outage(path: str, body: Any = None, method: Any = None) -> Any:
        nonlocal down
        down = down or method == "PATCH"
        if down:
            raise TimeoutError("Paperclip outage")
        return real_call(path, body, method)

    first = router.run(
        outage,
        router.Place("co", router_tests.LEAD),
        router_tests.ROUTING,
        router_tests.NOW,
    )
    assert first["routing:CAM-1"].startswith("failed")
    target = "nia" if reroute else "tarik"
    assert router_tests.go(desk) == {"routing:CAM-1": f"routed to {target}"}
    assert desk.issues["issue-CAM-1"]["assigneeAgentId"] == f"id-{target}"


def test_uncertain_activity_reports_without_changing_assignment_or_repeating() -> None:
    desk = ActivityDesk(router_tests.TEAM, [router_tests.ticket()])
    seed_intent(desk, 1, "id-tarik", "")
    real_call = desk.__call__

    def unreadable_activity(path: str, body: Any = None, method: Any = None) -> Any:
        if path.endswith("/activity"):
            raise TimeoutError("activity unavailable")
        return real_call(path, body, method)

    first = router.run(
        unreadable_activity,
        router.Place("co", router_tests.LEAD),
        router_tests.ROUTING,
        router_tests.NOW,
    )
    assert first == {"routing:CAM-1": "recovery-uncertain"}
    assert desk.issues["issue-CAM-1"]["assigneeAgentId"] is None
    uncertain = [
        row for row in rows(desk) if "campo:routing-recovery-uncertain:" in row["body"]
    ]
    assert len(uncertain) == 1
    before = list(desk.writes)

    second = router.run(
        unreadable_activity,
        router.Place("co", router_tests.LEAD),
        router_tests.ROUTING,
        router_tests.NOW,
    )
    assert second == {"routing:CAM-1": "recovery-uncertain"}
    assert desk.writes == before
    assert desk.issues["issue-CAM-1"]["assigneeAgentId"] is None


def test_later_human_choice_of_target_is_not_finished_as_router_intent() -> None:
    desk = ActivityDesk(router_tests.TEAM, [router_tests.ticket()])
    seed_intent(desk, 1, "id-tarik", "")
    desk("/api/issues/issue-CAM-1", {"assigneeAgentId": "id-nia"}, "PATCH")
    desk("/api/issues/issue-CAM-1", {"assigneeAgentId": "id-tarik"}, "PATCH")
    before = list(desk.writes)

    assert router_tests.go(desk) == {}
    assert desk.writes == before
    assert desk.issues["issue-CAM-1"]["assigneeAgentId"] == "id-tarik"
    assert not any("campo:routing:CAM-1:tarik:1" in row["body"] for row in rows(desk))


def test_stale_fresh_read_does_not_abort_a_landed_patch() -> None:
    desk = ActivityDesk(router_tests.TEAM, [router_tests.ticket()])
    seed_intent(desk, 1, "id-tarik", "")
    desk("/api/issues/issue-CAM-1", {"assigneeAgentId": "id-tarik"}, "PATCH")
    real_call = desk.__call__

    def stale_read(path: str, body: Any = None, method: Any = None) -> Any:
        result = real_call(path, body, method)
        if path == "/api/issues/issue-CAM-1" and body is None and method is None:
            return {**result, "assigneeAgentId": None}
        return result

    intents.reconcile_patch_failure(
        stale_read,
        desk.issues["issue-CAM-1"],
        "pool",
        "CAM-1",
        "id-tarik",
        "tarik",
        1,
        previous="",
    )
    assert not any("campo:routing-abort:" in row["body"] for row in rows(desk))


def test_available_previous_owner_cancels_stale_reroute_intent() -> None:
    desk = ActivityDesk(router_tests.TEAM, [router_tests.ticket()])
    assert router_tests.go(desk) == {"routing:CAM-1": "routed to tarik"}
    desk.runs = [router_tests.limit_run("id-tarik")]
    seed_intent(desk, 2, "id-nia", "id-tarik")

    # The quota reason is gone, but the old reroute intent was never applied.
    desk.runs = []
    before = [write for write in desk.writes if write[0] == "PATCH"]
    assert router_tests.go(desk) == {}
    assert desk.issues["issue-CAM-1"]["assigneeAgentId"] == "id-tarik"
    assert [write for write in desk.writes if write[0] == "PATCH"] == before
    assert any(
        "campo:routing-abort:CAM-1:2:id-nia" in row["body"] for row in rows(desk)
    )


def test_free_primary_cancels_stored_standby_intent() -> None:
    desk = ActivityDesk(
        availability_tests.standby_team(),
        [router_tests.ticket()],
        [availability_tests.cooldown_run("id-tarik")],
    )
    seed_intent(desk, 1, "id-standby", "")
    desk.runs = []

    assert router_tests.go(desk, routing=availability_tests.STANDBY_ROUTING) == {
        "routing:CAM-1": "routed to tarik"
    }
    assert desk.issues["issue-CAM-1"]["assigneeAgentId"] == "id-tarik"
    assert not any(
        write[0] == "PATCH" and write[2].get("assigneeAgentId") == "id-standby"
        for write in desk.writes
    )
    assert any(
        "campo:routing-abort:CAM-1:1:id-standby" in row["body"] for row in rows(desk)
    )


@pytest.mark.parametrize(
    ("action", "details", "assignee"),
    [
        (
            "issue.released",
            {"status": "todo", "_previous": {"status": "in_progress"}},
            None,
        ),
        ("issue.checked_out", {"agentId": "id-tarik"}, "id-tarik"),
    ],
)
def test_release_and_checkout_after_intent_preserve_assignment(
    action: str, details: dict[str, Any], assignee: str | None
) -> None:
    desk = ActivityDesk(router_tests.TEAM, [router_tests.ticket()])
    seed_intent(desk, 1, "id-tarik", "")
    issue = desk.issues["issue-CAM-1"]
    issue["assigneeAgentId"] = assignee
    desk.record_activity(issue, action, details)
    before = list(desk.writes)

    assert router_tests.go(desk) == {}
    assert desk.writes == before
    assert issue["assigneeAgentId"] == assignee


@pytest.mark.parametrize(
    "details",
    [
        {"changes": {"assigneeUserId": {"from": None, "to": "user-1"}}},
        {"assigneeUserId": "user-1"},
        {
            "assigneeAgentId": "id-nia",
            "_previous": {"assigneeAgentId": "id-tarik"},
        },
        {"assigneeAgentId": "id-nia"},
        {"changes": {"assigneeAgentId": "id-nia"}},
    ],
)
def test_unexpected_assignment_activity_fails_closed_as_unknown(
    details: dict[str, Any],
) -> None:
    desk = ActivityDesk(router_tests.TEAM, [router_tests.ticket()])
    seed_intent(desk, 1, "id-tarik", "")
    issue = desk.issues["issue-CAM-1"]
    desk.record_activity(issue, "issue.updated", details)

    assert router_tests.go(desk) == {"routing:CAM-1": "recovery-uncertain"}
    assert issue["assigneeAgentId"] is None
    assert not patches(desk)


def test_failed_patch_racing_manual_choice_does_not_write_final_marker() -> None:
    desk = ActivityDesk(router_tests.TEAM, [router_tests.ticket()])
    seed_intent(desk, 1, "id-tarik", "")
    # A person assigns someone else first and then picks the target manually.
    desk("/api/issues/issue-CAM-1", {"assigneeAgentId": "id-nia"}, "PATCH")
    desk("/api/issues/issue-CAM-1", {"assigneeAgentId": "id-tarik"}, "PATCH")

    intents.reconcile_patch_failure(
        desk,
        desk.issues["issue-CAM-1"],
        "pool",
        "CAM-1",
        "id-tarik",
        "tarik",
        1,
        previous="",
    )
    assert not any("campo:routing:CAM-1:tarik:1" in row["body"] for row in rows(desk))


@pytest.mark.parametrize(
    "fresh_override",
    [
        {},
        {"status": "in_progress"},
        {"status": "todo", "assigneeUserId": "user-1"},
    ],
)
def test_pending_intent_stops_on_empty_non_todo_or_user_assigned_fresh_read(
    fresh_override: dict[str, Any],
) -> None:
    desk = ActivityDesk(router_tests.TEAM, [router_tests.ticket()])
    seed_intent(desk, 1, "id-tarik", "")
    real_call = desk.__call__
    activity_reads = 0

    def altered(path: str, body: Any = None, method: Any = None) -> Any:
        nonlocal activity_reads
        if path.endswith("/activity"):
            activity_reads += 1
        if path == "/api/issues/issue-CAM-1" and body is None and method is None:
            if not fresh_override:
                return {}
            return {**real_call(path, body, method), **fresh_override}
        return real_call(path, body, method)

    before = list(desk.writes)
    assert (
        router.run(
            altered,
            router.Place("co", router_tests.LEAD),
            router_tests.ROUTING,
            router_tests.NOW,
        )
        == {}
    )
    assert activity_reads == 0
    assert desk.writes == before
