"""Pooled `todo` tickets form a ready queue the router drains (CAM-1448)."""

from datetime import timedelta

import pytest

from tests.test_routing_router import (
    FAST,
    LEAD,
    NOW,
    ROUTING,
    TEAM,
    Desk,
    agent,
    go,
    limit_run,
    ticket,
)

ENGINEER = {
    "models": ["a", "b", "c"],
    "default_tier": "standard",
    "max_open": {"junior": 1, "standard": 1, "senior": 2},
}


def test_a_ready_queue_drains_by_priority_without_the_lead():
    team = [agent("tarik", "standard", "a"), agent("nia", "standard", "b")]
    one = {"junior": 1, "standard": 1, "senior": 1}
    pool = {"models": ["a", "b"], "default_tier": "standard", "max_open": one}
    routing = {**FAST, "pools": {"engineer": pool}}
    desk = Desk(
        team,
        [
            ticket("CAM-1", priority="low"),
            ticket("CAM-2", priority="high"),
            ticket("CAM-3", priority="critical"),
            ticket("CAM-4", priority="critical", status="backlog"),
        ],
    )
    assert go(desk, routing=routing) == {
        "routing:CAM-3": "routed to nia",
        "routing:CAM-2": "routed to tarik",
        "routing:CAM-1": "queued",
    }
    writes = len(desk.writes)
    later = NOW + timedelta(hours=8)
    assert go(desk, later, routing) == {"routing:CAM-1": "queued"}
    assert len(desk.writes) == writes
    desk.issues["issue-CAM-3"]["status"] = "in_review"
    assert go(desk, later, routing) == {"routing:CAM-1": "routed to nia"}
    assert desk.issues["issue-CAM-4"]["assigneeAgentId"] is None
    desk.issues["issue-CAM-1"]["status"] = "done"
    writes = len(desk.writes)
    assert go(desk, later, routing) == {}
    assert len(desk.writes) == writes


@pytest.mark.parametrize("state", ["todo", "in_progress", "blocked", "cancelled"])
def test_a_ticket_waits_until_its_blockers_are_done(state):
    blocker = {"id": "issue-CAM-9", "identifier": "CAM-9", "status": state}
    desk = Desk(TEAM, [ticket(blockedBy=[blocker])])
    assert go(desk) == {"routing:CAM-1": "blocked by CAM-9"}
    assert desk.writes == []
    blocker["status"] = "done"
    assert go(desk) == {"routing:CAM-1": "routed to tarik"}


def test_a_blocked_ticket_is_never_escalated():
    blocker = {"id": "issue-CAM-9", "identifier": "CAM-9", "status": "todo"}
    desk = Desk([], [ticket(blockedBy=[blocker])])
    routing = {**FAST, "pools": {"engineer": ENGINEER}}
    for now in (NOW, NOW + timedelta(hours=8)):
        desk.agents = [{**TEAM[0], "status": "paused"}]
        assert go(desk, now, routing) == {"routing:CAM-1": "blocked by CAM-9"}
    assert desk.writes == []


def test_a_zero_limit_pool_waits_and_escalates():
    none = {"junior": 0, "standard": 0, "senior": 0}
    pool = {"models": ["a"], "default_tier": "standard", "max_open": none}
    routing = {**FAST, "pools": {"engineer": pool}}
    desk = Desk([TEAM[0]], [ticket()])
    assert go(desk, routing=routing) == {"routing:CAM-1": "waiting"}
    later = NOW + timedelta(hours=8)
    assert go(desk, later, routing) == {"routing:CAM-1": "escalated"}
    assert desk.issues["issue-CAM-1"]["assigneeAgentId"] == LEAD


def test_a_blocker_added_mid_pass_stops_a_standby_handoff():
    held = {**ENGINEER, "standby": "b"}
    routing = {**ROUTING, "pools": {"engineer": held}}
    blocker = {"id": "issue-CAM-9", "identifier": "CAM-9", "status": "todo"}

    class Late(Desk):
        def __call__(self, path, body=None, method=None):
            found = super().__call__(path, body, method)
            if path == "/api/issues/issue-CAM-1" and method is None:
                return {**found, "blockedBy": [blocker]}
            return found

    desk = Late(TEAM[:2], [ticket()], [limit_run("id-tarik")])
    assert go(desk, routing=routing) == {}
    assert desk.writes == []


def test_a_blocker_added_mid_pass_stops_an_assignment():
    blocker = {"id": "issue-CAM-9", "identifier": "CAM-9", "status": "todo"}

    class Late(Desk):
        def __call__(self, path, body=None, method=None):
            found = super().__call__(path, body, method)
            if path == "/api/issues/issue-CAM-1" and method is None:
                return {**found, "blockedBy": [blocker]}
            return found

    desk = Late(TEAM, [ticket()])
    assert go(desk) == {}
    assert desk.writes == []


def test_blocked_ineligible_tickets_are_not_reported_blocked():
    blocked_by = [{"identifier": "CAM-99", "status": "in_progress"}]
    user_owned = {
        **ticket("CAM-U1"),
        "assigneeUserId": "user-1",
        "blockedBy": blocked_by,
    }
    multi_pool = {
        **ticket("CAM-M1", labels=["pool:engineer", "pool:qa"]),
        "blockedBy": blocked_by,
    }
    agent_owned = {
        **ticket("CAM-A1", assigneeAgentId="tarik"),
        "blockedBy": blocked_by,
    }
    eligible_blocked = {
        **ticket("CAM-B1"),
        "blockedBy": blocked_by,
    }
    desk = Desk(TEAM, [user_owned, multi_pool, agent_owned, eligible_blocked])
    out = go(desk, NOW, ROUTING)
    assert "routing:CAM-U1" not in out
    assert out["routing:CAM-M1"] == "ambiguous-pool"
    assert "routing:CAM-A1" not in out
    assert out["routing:CAM-B1"] == "blocked by CAM-99"
