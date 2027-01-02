"""Failure-injection tests for recoverable pool routing writes."""

from typing import Any, cast

import pytest

from control_plane.routing import intents, router
from tests import test_agent_availability as availability_tests
from tests import test_routing_router as router_tests
from tests.routing_activity import ActivityDesk


def rows(desk: Any, issue: str = "issue-CAM-1") -> list[dict[str, Any]]:
    return cast(list[dict[str, Any]], desk.comments.get(issue, []))


def set_comment(desk: Any, callback: Any) -> None:
    desk.comment = callback


def final_rows(desk: Any, issue: str = "issue-CAM-1") -> list[dict[str, Any]]:
    return [row for row in rows(desk, issue) if "<!-- campo:routing:" in row["body"]]


def intent_rows(desk: Any, issue: str = "issue-CAM-1") -> list[dict[str, Any]]:
    return [
        row for row in rows(desk, issue) if "<!-- campo:routing-intent:" in row["body"]
    ]


def patches(desk: Any) -> list[tuple[str, str, dict[str, Any]]]:
    return [write for write in desk.writes if write[0] == "PATCH"]


def test_comment_lost_before_storage_leaves_ticket_routable_and_recovers() -> None:
    desk = ActivityDesk(router_tests.TEAM, [router_tests.ticket()])
    real_comment = desk.comment

    def lost_comment(issue: str, body: Any) -> Any:
        if body is not None:
            raise TimeoutError("comment response lost before storage")
        return real_comment(issue, body)

    set_comment(desk, lost_comment)
    first = router_tests.go(desk)
    assert first["routing:CAM-1"].startswith("failed")
    assert desk.issues["issue-CAM-1"]["assigneeAgentId"] is None

    set_comment(desk, real_comment)
    desk.runs = [router_tests.limit_run("id-tarik")]
    assert router_tests.go(desk) == {"routing:CAM-1": "routed to nia"}
    assert desk.issues["issue-CAM-1"]["assigneeAgentId"] == "id-nia"
    assert len(intent_rows(desk)) == 1
    assert len(final_rows(desk)) == 1


def test_intent_response_lost_does_not_duplicate_intent_or_assignment() -> None:
    desk = ActivityDesk(router_tests.TEAM, [router_tests.ticket()])
    real_comment = desk.comment

    def lost_intent_response(issue: str, body: Any) -> Any:
        if body is None:
            return real_comment(issue, body)
        row = real_comment(issue, body)
        if "campo:routing-intent:" in body["body"]:
            raise TimeoutError("intent stored; response lost")
        return row

    set_comment(desk, lost_intent_response)
    first = router_tests.go(desk)
    assert first == {"routing:CAM-1": "routed to tarik"}
    assert len(intent_rows(desk)) == 1
    assert desk.issues["issue-CAM-1"]["assigneeAgentId"] == "id-tarik"

    set_comment(desk, real_comment)
    assert router_tests.go(desk) == {}
    assert desk.issues["issue-CAM-1"]["assigneeAgentId"] == "id-tarik"
    assert len(intent_rows(desk)) == 1
    assert len(final_rows(desk)) == 1
    assert len(patches(desk)) == 1
    before = list(desk.writes)
    assert router_tests.go(desk) == {}
    assert desk.writes == before


def test_patch_response_lost_only_writes_missing_final_comment() -> None:
    desk = ActivityDesk(router_tests.TEAM, [router_tests.ticket()])
    real_call = desk.__call__

    def lost_patch_response(path: str, body: Any = None, method: Any = None) -> Any:
        if method == "PATCH" and path.endswith("issue-CAM-1"):
            real_call(path, body, method)
            raise TimeoutError("PATCH stored; response lost")
        return real_call(path, body, method)

    first = router.run(
        lost_patch_response,
        router.Place("co", router_tests.LEAD),
        router_tests.ROUTING,
        router_tests.NOW,
    )
    assert first["routing:CAM-1"].startswith("failed")
    assert desk.issues["issue-CAM-1"]["assigneeAgentId"] == "id-tarik"
    assert len(final_rows(desk)) == 1

    assert router_tests.go(desk) == {}
    assert desk.issues["issue-CAM-1"]["assigneeAgentId"] == "id-tarik"
    assert len(patches(desk)) == 1
    assert len(intent_rows(desk)) == 1
    assert len(final_rows(desk)) == 1
    before = list(desk.writes)
    assert router_tests.go(desk) == {}
    assert desk.writes == before


def test_patch_failure_can_be_retried_after_aborting_the_intent() -> None:
    desk = ActivityDesk(router_tests.TEAM, [router_tests.ticket()])
    real_call = desk.__call__

    def failed_patch(path: str, body: Any = None, method: Any = None) -> Any:
        if method == "PATCH" and path.endswith("issue-CAM-1"):
            raise RuntimeError("PATCH failed before storage")
        return real_call(path, body, method)

    first = router.run(
        failed_patch,
        router.Place("co", router_tests.LEAD),
        router_tests.ROUTING,
        router_tests.NOW,
    )
    assert first["routing:CAM-1"].startswith("failed")
    assert len(intent_rows(desk)) == 1
    assert len(final_rows(desk)) == 0
    assert "campo:routing-abort:CAM-1:1:id-tarik" in rows(desk)[-1]["body"]

    assert router_tests.go(desk) == {"routing:CAM-1": "routed to tarik"}
    assert desk.issues["issue-CAM-1"]["assigneeAgentId"] == "id-tarik"
    assert len(intent_rows(desk)) == 2
    assert len(final_rows(desk)) == 1
    assert "campo:routing:CAM-1:tarik:2" in final_rows(desk)[-1]["body"]


def test_restored_owner_is_preserved_when_pending_patch_is_unconfirmed() -> None:
    desk = ActivityDesk(router_tests.TEAM, [router_tests.ticket()])
    assert router_tests.go(desk) == {"routing:CAM-1": "routed to tarik"}
    desk.runs = [router_tests.limit_run("id-tarik")]
    real_call = desk.__call__
    real_comment = desk.comment

    def lost_reroute_patch_response(
        path: str, body: Any = None, method: Any = None
    ) -> Any:
        if method == "PATCH" and path.endswith("issue-CAM-1"):
            real_call(path, body, method)
            raise TimeoutError("reroute PATCH stored; response lost")
        return real_call(path, body, method)

    def failed_recovery_final(issue: str, body: Any) -> Any:
        if body is not None and "<!-- campo:routing:CAM-1:nia:2 -->" in body["body"]:
            raise TimeoutError("recovery final marker failed before storage")
        return real_comment(issue, body)

    set_comment(desk, failed_recovery_final)
    first = router.run(
        lost_reroute_patch_response,
        router.Place("co", router_tests.LEAD),
        router_tests.ROUTING,
        router_tests.NOW,
    )
    assert first["routing:CAM-1"].startswith("failed")
    assert desk.issues["issue-CAM-1"]["assigneeAgentId"] == "id-nia"
    assert len(intent_rows(desk)) == 2
    assert len(final_rows(desk)) == 1

    # A human restores Tarik after the lost response; quota is clear again.
    desk.issues["issue-CAM-1"]["assigneeAgentId"] = "id-tarik"
    desk.runs = []
    set_comment(desk, real_comment)
    before = list(desk.writes)
    assert router_tests.go(desk) == {}
    assert desk.issues["issue-CAM-1"]["assigneeAgentId"] == "id-tarik"
    assert desk.writes == before
    assert len(patches(desk)) == 2
    assert len(final_rows(desk)) == 1

    # Quota alone is not proof that the original PATCH failed.
    desk.runs = [router_tests.limit_run("id-tarik")]
    assert router_tests.go(desk) == {}
    assert desk.issues["issue-CAM-1"]["assigneeAgentId"] == "id-tarik"
    assert desk.writes == before


def test_patch_failure_after_previous_router_assignment_is_recoverable() -> None:
    desk = ActivityDesk(router_tests.TEAM, [router_tests.ticket()])
    assert router_tests.go(desk) == {"routing:CAM-1": "routed to tarik"}
    desk.runs = [router_tests.limit_run("id-tarik")]
    real_call = desk.__call__

    def failed_patch(path: str, body: Any = None, method: Any = None) -> Any:
        if method == "PATCH" and path.endswith("issue-CAM-1"):
            raise RuntimeError("re-route PATCH failed before storage")
        return real_call(path, body, method)

    first = router.run(
        failed_patch,
        router.Place("co", router_tests.LEAD),
        router_tests.ROUTING,
        router_tests.NOW,
    )
    assert first["routing:CAM-1"].startswith("failed")
    assert desk.issues["issue-CAM-1"]["assigneeAgentId"] == "id-tarik"
    assert len(intent_rows(desk)) == 2
    assert len(final_rows(desk)) == 1
    assert "campo:routing-abort:CAM-1:2:id-nia" in rows(desk)[-1]["body"]

    assert router_tests.go(desk) == {"routing:CAM-1": "routed to nia"}
    assert desk.issues["issue-CAM-1"]["assigneeAgentId"] == "id-nia"
    assert len(intent_rows(desk)) == 3
    assert len(final_rows(desk)) == 2
    assert "campo:routing:CAM-1:nia:3" in final_rows(desk)[-1]["body"]


@pytest.mark.parametrize("manual", ["reassign", "unassign"])
def test_human_choice_after_a_completed_route_is_preserved(manual: str) -> None:
    desk = ActivityDesk(router_tests.TEAM, [router_tests.ticket()])
    assert router_tests.go(desk) == {"routing:CAM-1": "routed to tarik"}
    issue = desk.issues["issue-CAM-1"]
    if manual == "reassign":
        issue["assigneeAgentId"] = "id-nia"
        desk.runs = [router_tests.limit_run("id-nia")]
    else:
        issue["assigneeAgentId"] = None
    before = list(desk.writes)
    assert router_tests.go(desk) == {}
    assert desk.writes == before
    assert issue["assigneeAgentId"] == ("id-nia" if manual == "reassign" else None)


def test_legacy_agent_id_marker_still_allows_router_owned_reroute() -> None:
    desk = ActivityDesk(
        router_tests.TEAM,
        [router_tests.ticket(assigneeAgentId="id-tarik")],
        [router_tests.limit_run("id-tarik")],
    )
    desk.comments["issue-CAM-1"] = [
        {
            "body": "<!-- campo:routing:CAM-1:id-tarik:1 -->",
            "createdAt": router_tests.stamp(router_tests.NOW),
        }
    ]
    assert router_tests.go(desk) == {"routing:CAM-1": "routed to nia"}
    assert desk.issues["issue-CAM-1"]["assigneeAgentId"] == "id-nia"
    assert "campo:routing:CAM-1:nia:2" in final_rows(desk)[-1]["body"]


def test_standby_marker_uses_identity_and_can_reroute_before_start() -> None:
    desk = availability_tests.Desk(
        availability_tests.standby_team(),
        [availability_tests.ticket()],
        [availability_tests.cooldown_run("id-tarik")],
    )
    assert availability_tests.go(desk, routing=availability_tests.STANDBY_ROUTING) == {
        "routing:CAM-1": "routed to standby id-standby"
    }
    assert "campo:routing:CAM-1:standby:1" in final_rows(desk)[-1]["body"]

    # The primary is free again; the standby hits quota before starting.
    desk.runs = [availability_tests.cooldown_run("id-standby", "r2")]
    assert availability_tests.go(desk, routing=availability_tests.STANDBY_ROUTING) == {
        "routing:CAM-1": "routed to tarik"
    }
    assert desk.issues["issue-CAM-1"]["assigneeAgentId"] == "id-tarik"


def test_legacy_standby_agent_id_marker_is_also_recoverable() -> None:
    desk = availability_tests.Desk(
        availability_tests.standby_team(),
        [availability_tests.ticket()],
        [availability_tests.cooldown_run("id-tarik")],
    )
    assert availability_tests.go(desk, routing=availability_tests.STANDBY_ROUTING) == {
        "routing:CAM-1": "routed to standby id-standby"
    }
    final_rows(desk)[-1]["body"] = final_rows(desk)[-1]["body"].replace(
        "campo:routing:CAM-1:standby:1",
        "campo:routing:CAM-1:id-standby:1",
    )
    desk.runs = [availability_tests.cooldown_run("id-standby", "r2")]
    assert availability_tests.go(desk, routing=availability_tests.STANDBY_ROUTING) == {
        "routing:CAM-1": "routed to tarik"
    }
    assert desk.issues["issue-CAM-1"]["assigneeAgentId"] == "id-tarik"


def test_final_comment_response_lost_does_not_duplicate_marker_or_patch() -> None:
    desk = ActivityDesk(router_tests.TEAM, [router_tests.ticket()])
    real_comment = desk.comment

    def lost_final_response(issue: str, body: Any) -> Any:
        if body is None:
            return real_comment(issue, body)
        row = real_comment(issue, body)
        if "<!-- campo:routing:CAM-1:tarik:1 -->" in body["body"]:
            raise TimeoutError("final marker stored; response lost")
        return row

    set_comment(desk, lost_final_response)
    first = router_tests.go(desk)
    assert first["routing:CAM-1"].startswith("failed")
    assert len(final_rows(desk)) == 1
    set_comment(desk, real_comment)
    before = list(desk.writes)
    assert router_tests.go(desk) == {}
    assert desk.writes == before
    assert len(patches(desk)) == 1


def test_final_comment_failure_before_storage_only_retries_comment() -> None:
    desk = ActivityDesk(router_tests.TEAM, [router_tests.ticket()])
    real_comment = desk.comment

    def failed_final(issue: str, body: Any) -> Any:
        if body is not None and "<!-- campo:routing:CAM-1:tarik:1 -->" in body["body"]:
            raise TimeoutError("final marker failed before storage")
        return real_comment(issue, body)

    set_comment(desk, failed_final)
    first = router_tests.go(desk)
    assert first["routing:CAM-1"].startswith("failed")
    assert desk.issues["issue-CAM-1"]["assigneeAgentId"] == "id-tarik"
    assert len(final_rows(desk)) == 0
    set_comment(desk, real_comment)
    assert router_tests.go(desk) == {}
    assert len(patches(desk)) == 1
    assert len(intent_rows(desk)) == 1
    assert len(final_rows(desk)) == 1


def test_manual_unassign_after_lost_patch_response_is_preserved() -> None:
    desk = ActivityDesk(router_tests.TEAM, [router_tests.ticket()])
    real_call = desk.__call__

    def lost_patch_response(path: str, body: Any = None, method: Any = None) -> Any:
        if method == "PATCH" and path.endswith("issue-CAM-1"):
            real_call(path, body, method)
            raise TimeoutError("PATCH stored; response lost")
        return real_call(path, body, method)

    first = router.run(
        lost_patch_response,
        router.Place("co", router_tests.LEAD),
        router_tests.ROUTING,
        router_tests.NOW,
    )
    assert first["routing:CAM-1"].startswith("failed")
    assert len(final_rows(desk)) == 1
    desk.issues["issue-CAM-1"]["assigneeAgentId"] = None
    before = list(desk.writes)
    assert router_tests.go(desk) == {}
    assert desk.writes == before
    assert desk.issues["issue-CAM-1"]["assigneeAgentId"] is None


def test_lost_final_marker_recovers_and_reroutes_after_quota_hits() -> None:
    desk = ActivityDesk(router_tests.TEAM, [router_tests.ticket()])
    real_comment = desk.comment

    def failed_final(issue: str, body: Any) -> Any:
        if body is not None and "<!-- campo:routing:CAM-1:tarik:1 -->" in body["body"]:
            raise TimeoutError("final marker failed before storage")
        return real_comment(issue, body)

    set_comment(desk, failed_final)
    assert router_tests.go(desk)["routing:CAM-1"].startswith("failed")
    assert desk.issues["issue-CAM-1"]["assigneeAgentId"] == "id-tarik"

    set_comment(desk, real_comment)
    desk.runs = [router_tests.limit_run("id-tarik")]
    assert router_tests.go(desk) == {"routing:CAM-1": "routed to nia"}
    assert desk.issues["issue-CAM-1"]["assigneeAgentId"] == "id-nia"
    assert [row["body"].splitlines()[-1] for row in final_rows(desk)] == [
        "<!-- campo:routing:CAM-1:tarik:1 -->",
        "<!-- campo:routing:CAM-1:nia:2 -->",
    ]


@pytest.mark.parametrize("manual", ["reassign", "unassign"])
def test_human_choice_while_an_intent_is_pending_is_preserved(manual: str) -> None:
    desk = ActivityDesk(router_tests.TEAM, [router_tests.ticket()])
    real_comment = desk.comment

    def failed_final(issue: str, body: Any) -> Any:
        if body is not None and "<!-- campo:routing:CAM-1:tarik:1 -->" in body["body"]:
            raise TimeoutError("final marker failed before storage")
        return real_comment(issue, body)

    set_comment(desk, failed_final)
    assert router_tests.go(desk)["routing:CAM-1"].startswith("failed")
    issue = desk.issues["issue-CAM-1"]
    if manual == "reassign":
        issue["assigneeAgentId"] = "id-nia"
        desk.runs = [router_tests.limit_run("id-nia")]
    else:
        issue["assigneeAgentId"] = None
    set_comment(desk, real_comment)
    before = list(desk.writes)
    assert router_tests.go(desk) == {}
    assert desk.writes == before
    assert issue["assigneeAgentId"] == ("id-nia" if manual == "reassign" else None)


def test_lost_recovery_response_does_not_duplicate_the_final_marker() -> None:
    desk = ActivityDesk(router_tests.TEAM, [router_tests.ticket()])
    real_comment = desk.comment

    def failed_first_final(issue: str, body: Any) -> Any:
        if body is not None and "<!-- campo:routing:CAM-1:tarik:1 -->" in body["body"]:
            raise TimeoutError("first final marker failed before storage")
        return real_comment(issue, body)

    set_comment(desk, failed_first_final)
    assert router_tests.go(desk)["routing:CAM-1"].startswith("failed")

    def lost_recovery_response(issue: str, body: Any) -> Any:
        if body is None:
            return real_comment(issue, body)
        row = real_comment(issue, body)
        if "<!-- campo:routing:CAM-1:tarik:1 -->" in body["body"]:
            raise TimeoutError("recovery marker stored; response lost")
        return row

    set_comment(desk, lost_recovery_response)
    assert router_tests.go(desk)["routing:CAM-1"].startswith("failed")
    assert len(final_rows(desk)) == 1
    set_comment(desk, real_comment)
    before = list(desk.writes)
    assert router_tests.go(desk) == {}
    assert desk.writes == before
    assert len(final_rows(desk)) == 1
    assert len(patches(desk)) == 1


def test_a_newer_abort_does_not_resurrect_an_older_intent() -> None:
    comments = [
        {"body": "<!-- campo:routing-intent:CAM-1:1:id-tarik:- -->"},
        {"body": "<!-- campo:routing-intent:CAM-1:2:id-nia:- -->"},
        {"body": "<!-- campo:routing-abort:CAM-1:2:id-nia -->"},
    ]
    assert intents.pending(comments, [], "CAM-1") is None
