"""Verify the owner and stage survive delivery races."""

from datetime import UTC, datetime, timedelta

import pytest

from control_plane.clients.http import ClientError
from control_plane.delivery import board, merge, policy, pool
from tests.test_autonomous_merge import CONF, GREEN, NOW, SAFE, Board, Forge
from tests.test_delivery import AGENT, HEAD, LEAD, OTHER, Paperclip, mk, pull, run


def work(key):
    return {
        "id": key,
        "projectId": "proj",
        "status": "in_progress",
        "assigneeAgentId": OTHER,
        "executionPolicy": policy.stages(AGENT),
    }


def handoff(issue):
    issue.update(
        status="in_review",
        assigneeAgentId=AGENT,
        returnAssignee=OTHER,
        executionState={
            "status": "pending",
            "currentParticipant": {"type": "agent", "agentId": AGENT},
        },
    )


@pytest.mark.parametrize("fresh", ["in_review", "in_progress", "done", "cancelled"])
def test_cam_2565_handoff_after_list_preserves_stage(fresh, capsys):
    desk = Paperclip()
    issue = desk.issues["task"] = work("task")

    def race(path, body=None, method=None):
        rows = desk(path, body, method)
        if "/issues?" in path:
            handoff(issue)
            issue["status"] = fresh
            if fresh in ("done", "cancelled"):
                issue["executionState"] = None
        return rows

    run(race, [], [], mk(lead=LEAD))
    assert issue["assigneeAgentId"] == AGENT
    assert issue["status"] == fresh
    assert not any(m == "PATCH" for m, _, _ in desk.sent)
    if fresh in ("in_review", "in_progress"):
        assert issue["executionState"]["status"] == "pending"
        assert "deferred_writes=1" in capsys.readouterr().err


@pytest.mark.parametrize("status", [409, 422])
def test_backfill_guard_rejects_race_and_continues(status, capsys):
    desk = Paperclip()
    first = desk.issues["first"] = work("first")
    first["executionPolicy"] = policy.stages(OTHER)
    second = desk.issues["second"] = work("second")
    second["executionPolicy"] = None

    def race(path, body=None, method=None):
        if method == "PATCH" and path.endswith("/first"):
            assert body == {
                "expectedExecutionPolicy": first["executionPolicy"],
                "executionPolicy": policy.stages(AGENT),
            }
            if status == 409:
                first["executionPolicy"] = policy.stages(LEAD)
            else:
                handoff(first)
            raise ClientError(method, path, status)
        return desk(path, body, method)

    run(race, [], [], mk(lead=LEAD))
    assert first["executionPolicy"] == policy.stages(LEAD if status == 409 else OTHER)
    assert first["status"] == ("in_progress" if status == 409 else "in_review")
    assert second["executionPolicy"] == policy.stages(AGENT)
    assert second["reviewPolicy"] == "not_creator"
    err = capsys.readouterr().err
    assert err.count("delivery deferred issue=first") == 1
    assert "deferred_writes=1" in err
    run(desk, [], [])
    assert "deferred_writes=0" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("status", "age", "blocked"),
    [
        ("running", 100, True),
        ("queued", 10, True),
        ("starting", 10, True),
        ("queued", 31, False),
        ("starting", 31, False),
        ("error", 0, True),
        ("invalid", 0, True),
    ],
)
def test_issue_check_after_empty_snapshot(status, age, blocked):
    desk = Paperclip()
    issue = desk.issues["t"] = work("t")

    def api(path, body=None, method=None):
        if path == "/api/issues/t/live-runs":
            if status == "error":
                raise OSError("read failed")
            if status == "invalid":
                return [None]
            return [
                {
                    "status": status,
                    "createdAt": (
                        datetime.now(UTC) - timedelta(seconds=age)
                    ).isoformat(),
                }
            ]
        return desk(path, body, method)

    busy = board.busy_issues(api, "co")
    assert busy == frozenset()
    board.assign(api, issue, LEAD, busy=busy)
    assert issue["assigneeAgentId"] == (OTHER if blocked else LEAD)


@pytest.mark.parametrize("availability", ["available", "unknown", "paused"])
def test_review_handoff_requires_positive_unavailability(availability):
    desk = Paperclip()
    run(desk, [pull()], [])
    task = desk.one(f"PR-6@{HEAD}")
    handoff(task)
    desk.sent.clear()
    roster = pool.Roster(
        "qa",
        ranked=(OTHER, AGENT) if availability == "available" else (OTHER,),
        replaceable=frozenset({AGENT}) if availability == "paused" else frozenset(),
    )
    run(desk, [pull()], [], mk(roster))
    patches = [body for method, _, body in desk.sent if method == "PATCH"]
    if availability != "paused":
        assert patches == []
        assert task["status"] == "in_review"
        assert task["assigneeAgentId"] == AGENT
        return
    assert patches == [
        {"executionPolicy": None},
        {"status": "todo", "assigneeAgentId": OTHER},
    ]
    assert task["executionPolicy"] is None
    assert task["executionState"] is None
    assert task["assigneeAgentId"] == OTHER
    assert task["status"] == "todo"
    desk.sent.clear()
    desk(f"/api/issues/{task['id']}", {"status": "done"}, "PATCH")
    assert task["status"] == "done"
    assert task["assigneeAgentId"] == OTHER
    assert len([m for m, _, _ in desk.sent if m == "PATCH"]) == 1


def test_red_main_skips_backfill_and_closes_without_handoff():
    desk = Board()
    issue = desk.issues["pause"] = {
        **work("pause"),
        "description": "<!-- campo:main-red@sha -->",
        "executionPolicy": None,
    }
    assert board.backfill(desk, CONF, AGENT, LEAD) == []
    assert issue["executionPolicy"] is None
    issue["executionPolicy"] = policy.stages(AGENT)
    forge = Forge([], [], GREEN, SAFE)
    forge.main_statuses = GREEN
    merge.guard_main(forge, desk, CONF, NOW)
    assert issue["status"] == "done"
    assert issue["assigneeAgentId"] == OTHER
    assert issue["executionPolicy"] is None


@pytest.mark.parametrize("action", ["review", "reopen", "close", "backfill"])
def test_late_run_blocks_each_stage_write(action, capsys):
    desk = Paperclip()
    run(desk, [pull()], [])
    task = desk.one(f"PR-6@{HEAD}")
    if action == "reopen":
        task["status"] = "done"
    if action == "backfill":
        task = desk.issues["ordinary"] = work("ordinary")
        task["executionPolicy"] = policy.stages(OTHER)
    desk.sent.clear()

    def late(path, body=None, method=None):
        if path == f"/api/issues/{task['id']}/live-runs":
            return [{"status": "running"}]
        return desk(path, body, method)

    before = dict(task)
    if action == "close":
        board.close(late, task, "superseded", "old")
        assert not desk.comments
    elif action == "backfill":
        board.backfill(late, mk(), AGENT, LEAD)
    else:
        run(late, [pull()], [], mk(pool.Roster("qa", ranked=(OTHER,))))
    assert task == before
    assert not any(m == "PATCH" for m, _, _ in desk.sent)
    assert f"action={action}" in capsys.readouterr().err


@pytest.mark.parametrize("execution", [None, policy.stages(AGENT)])
def test_backfill_checks_for_runs_before_either_policy(execution):
    issue = work("ordinary")
    issue["executionPolicy"] = execution

    def busy(path, body=None, method=None):
        assert path == "/api/issues/ordinary/live-runs"
        return [{"status": "running"}]

    assert not policy.stamp(busy, issue, AGENT, LEAD)


def test_replaceable_excludes_unknown_unavailability_and_checks_status_and_lifecycle():
    from unittest.mock import patch

    from control_plane.routing import availability
    from tests.test_routing_router import ROUTING, TEAM, Desk, limit_run

    paused_status = {
        **TEAM[0],
        "id": "id-ps",
        "status": "paused",
        "lifecycleState": "ready",
    }
    paused_life = {
        **TEAM[0],
        "id": "id-pl",
        "status": "idle",
        "lifecycleState": "paused",
    }
    term_status = {
        **TEAM[0],
        "id": "id-ts",
        "status": "terminated",
        "lifecycleState": "ready",
    }
    term_life = {
        **TEAM[0],
        "id": "id-tl",
        "status": "idle",
        "lifecycleState": "terminated",
    }
    active = {**TEAM[0], "id": "id-ok", "status": "idle", "lifecycleState": "ready"}
    desk = Desk(
        [TEAM[0], paused_status, paused_life, term_status, term_life, active],
        [],
        [limit_run("id-nia")],
    )
    orig = availability.unavailable

    def fake_unavail(agent, *args):
        if agent.get("id") == "id-tarik":
            return availability.Unavailable("id-tarik", "usage unreadable", until=None)
        return orig(agent, *args)

    with patch.object(availability, "unavailable", fake_unavail):
        roster = pool.build(desk, "co", ROUTING, "engineer", NOW)
    assert "id-tarik" not in roster.replaceable
    assert "id-ok" not in roster.replaceable
    assert {"id-ps", "id-pl", "id-ts", "id-tl"} <= roster.replaceable


@pytest.mark.parametrize(
    ("status", "assignee", "pending", "deferred"),
    [
        ("done", OTHER, False, False),
        ("cancelled", OTHER, False, False),
        ("in_progress", LEAD, False, False),
        ("in_review", OTHER, False, True),
        ("in_progress", OTHER, True, True),
    ],
)
def test_assign_rereads_and_defers_active_review_stages(
    status, assignee, pending, deferred, capsys
):
    desk = Paperclip()
    stale = work("t")
    fresh = desk.issues["t"] = work("t")
    fresh.update(status=status, assigneeAgentId=assignee)
    if pending:
        fresh["executionState"] = {
            "status": "pending",
            "currentParticipant": {"type": "agent", "agentId": OTHER},
        }
    desk.sent.clear()
    board.assign(desk, stale, LEAD)
    assert not any(m == "PATCH" for m, _, _ in desk.sent)
    assert fresh["assigneeAgentId"] == assignee
    err = capsys.readouterr().err
    assert ("reason=stage-active" in err) == deferred
