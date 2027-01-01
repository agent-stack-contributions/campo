"""A closed review task gets one retry, even after an interrupted write."""

from datetime import timedelta

import pytest

from control_plane.delivery import pool, reconcile
from tests.test_delivery import (
    AGENT,
    HEAD,
    LEAD,
    NOW,
    OLD,
    OTHER,
    Paperclip,
    mk,
    pull,
    review,
    run,
)

KEY = f"PR-6@{HEAD}"


@pytest.mark.parametrize("requested", [False, True])
def test_comment_only_stops_after_one_reopen(requested):
    desk = Paperclip()
    target = mk(lead=LEAD, sla_hours=1)
    login = "pc-" + AGENT.replace("-", "") if requested else "shared"
    pr = pull(user={"login": "shared"})
    rows = [review("COMMENTED", id=2, user={"login": login})]
    if requested:
        pr["requested_reviewers"] = [{"login": login}]
        rows.insert(0, review("APPROVED", id=1, user={"login": "independent"}))
    assert run(desk, [pr], rows, target) == {KEY: "open"}
    child = desk.one(f"{KEY}:req:{AGENT}" if requested else KEY)
    tracker = desk.one("PR-6")
    tracker["assigneeAgentId"] = OTHER
    desk.sent.clear()
    for action in ("reopened", "waiting", "waiting", "waiting"):
        child["status"] = "done"
        assert run(desk, [pr], rows, target) == {KEY: action}
    assert tracker["assigneeAgentId"] == LEAD
    assert len([b for b in desk.bodies(tracker["id"]) if "no-verdict:" in b]) == 1
    assert child["status"] == "done"
    assert len(desk.bodies(child["id"])) == 1
    assert [
        m for m, p, _ in desk.sent if p == f"/api/issues/{child['id']}" and m == "PATCH"
    ] == ["PATCH"]
    for hour in (2, 3):
        assert run(desk, [pr], rows, target, NOW + timedelta(hours=hour)) == {
            KEY: "escalated"
        }
    assert len([b for b in desk.bodies(tracker["id"]) if ":stall " in b]) == 1
    assert len(desk.bodies(child["id"])) == 1


@pytest.mark.parametrize("fail_patch", [False, True])
def test_only_a_successful_patch_spends_the_retry(fail_patch):
    desk = Paperclip()
    run(desk, [pull()], [])
    child = desk.one(KEY)
    child["status"] = "done"
    path = f"/api/issues/{child['id']}"

    def interrupted(route, body=None, method=None):
        if body and route == (path if fail_patch else path + "/comments"):
            raise RuntimeError("write failed")
        return desk(route, body, method)

    assert run(interrupted, [pull()], [])[KEY].startswith(reconcile.FAILED)
    assert child["status"] == ("done" if fail_patch else "todo")
    child["status"] = "done"
    assert run(desk, [pull()], [])[KEY] == ("reopened" if fail_patch else "waiting")
    child["status"] = "done"
    assert run(desk, [pull()], [])[KEY] == "waiting"


def test_retries_follow_the_assignee_and_commit():
    desk = Paperclip()
    run(desk, [pull()], [])
    child = desk.one(KEY)
    child["status"] = "cancelled"
    assert run(desk, [pull()], [])[KEY] == "reopened"
    child["status"] = "done"
    replacement = mk(pool.Roster("qa", members=(OTHER,), ranked=(OTHER,)))
    child["activeRun"] = {"id": "busy"}
    assert run(desk, [pull()], [], replacement)[KEY] == "deferred"
    child.pop("activeRun")
    assert run(desk, [pull()], [], replacement)[KEY] == "reopened"
    assert child["executionPolicy"] is None
    desk(f"/api/issues/{child['id']}", {"status": "done"}, "PATCH")
    assert child["status"] == "done"
    assert run(desk, [pull()], [])[KEY] == "waiting"
    assert run(desk, [pull(head=OLD)], []) == {f"PR-6@{OLD}": "open"}
