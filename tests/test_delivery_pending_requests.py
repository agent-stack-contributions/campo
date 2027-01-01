"""Unit tests for pending requested reviewers and mixed verdicts on a PR head."""

from datetime import UTC, datetime, timedelta

from control_plane.delivery import pool, reconcile, states
from tests.test_delivery import HEAD as DEL_HEAD
from tests.test_delivery import NOW as DEL_NOW
from tests.test_delivery import FakeGitProvider, Paperclip, mk, pull, review

REV_A_ID = "aaaaaaaa-1111-4222-8333-444444444444"
REV_B_ID = "bbbbbbbb-1111-4222-8333-444444444444"
REV_A_LOGIN = f"pc-{REV_A_ID.replace('-', '')}"
REV_B_LOGIN = f"pc-{REV_B_ID.replace('-', '')}"


def _roster(ranked=(REV_B_ID, REV_A_ID), out=None):
    return pool.Roster(
        pool="qa",
        members=(REV_A_ID, REV_B_ID),
        ranked=ranked,
        out=out or {},
    )


def test_mixed_verdicts_on_same_head_keeps_changes_requested():
    """A later APPROVED from reviewer B must not mask reviewer A's REQUEST_CHANGES."""
    now = datetime(2026, 12, 21, 20, 0, tzinfo=UTC)
    pr = pull(user={"login": "author"})
    policy = states.Policy(reviewer="", fallback="", lead="lead", stall_after=24.0)
    rows = [
        review(
            "REQUEST_CHANGES",
            id=11,
            user={"login": "rev-a"},
            submitted_at="2026-12-21T16:00:00Z",
        ),
        review(
            "APPROVED",
            id=12,
            user={"login": "rev-b"},
            submitted_at="2026-12-21T16:30:00Z",
        ),
    ]
    verdict = states.classify(pr, rows, [], policy, now)
    assert verdict.state == states.CHANGES_REQUESTED
    assert verdict.review_id == 11
    assert verdict.login == "rev-a"


def test_pending_requested_reviewer_gets_dedicated_task_until_approved():
    """Approved PR with an active requested reviewer opens :req: task and clears once approved."""
    desk = Paperclip()
    pr = pull(
        user={"login": "human"},
        requested_reviewers=[{"login": REV_A_LOGIN}, {"login": REV_B_LOGIN}],
    )
    target = mk(roster=_roster())
    assert reconcile.reconcile(FakeGitProvider([pr], []), desk, target, DEL_NOW) == {
        f"PR-6@{DEL_HEAD}": "open"
    }
    primary = desk.one(f"PR-6@{DEL_HEAD}")
    assert primary["assigneeAgentId"] == REV_A_ID
    primary["assigneeAgentId"] = REV_B_ID
    primary["status"] = "done"

    rows = [review("APPROVED", id=20, user={"login": REV_B_LOGIN})]
    res = reconcile.reconcile(
        FakeGitProvider([pr], rows), desk, target, DEL_NOW + timedelta(minutes=5)
    )
    assert res == {f"PR-6@{DEL_HEAD}": "open"}
    assert primary["status"] == "done"
    req_task = desk.one(f"PR-6@{DEL_HEAD}:req:{REV_A_ID}")
    assert req_task["assigneeAgentId"] == REV_A_ID
    assert req_task["status"] == "todo"
    assert DEL_HEAD[:12] in req_task["title"]

    key = f"PR-6@{DEL_HEAD}:req:{REV_A_ID}"
    desk.issues[key] = desk.issues.pop(f"{target.slug}:{key}")
    req_task["idempotencyKey"] = key
    assert (
        reconcile.reconcile(FakeGitProvider([pr], rows), desk, target, DEL_NOW) == res
    )
    assert f"{target.slug}:{key}" not in desk.issues

    rows.append(review("APPROVED", id=21, user={"login": REV_A_LOGIN}))
    assert (
        states.pending_requested_agents(
            pr, rows, head=DEL_HEAD, inactive_reviewers=frozenset()
        )
        == ()
    )
    res2 = reconcile.reconcile(
        FakeGitProvider([pr], rows), desk, target, DEL_NOW + timedelta(minutes=10)
    )
    assert res2 == {f"PR-6@{DEL_HEAD}": "approved"}


def test_pending_requested_agents_skips_paused_and_fails_closed():
    """Paused requested reviewers are skipped; unknown /agents state returns empty."""
    paused_id = "cccccccc-1111-4222-8333-444444444444"
    active_id = "dddddddd-1111-4222-8333-444444444444"
    paused_login = f"pc-{paused_id.replace('-', '')}"
    active_login = f"pc-{active_id.replace('-', '')}"
    pr = pull(
        user={"login": "human"},
        requested_reviewers=[{"login": paused_login}, {"login": active_login}],
    )
    assert states.pending_requested_agents(
        pr, [], head=DEL_HEAD, inactive_reviewers=frozenset({paused_id, paused_login})
    ) == (active_id,)
    assert (
        states.pending_requested_agents(pr, [], head=DEL_HEAD, inactive_reviewers=None)
        == ()
    )


def test_cooling_pending_requested_reviewer_waits_and_chases_after_sla():
    """Cooling pending reviewer posts one wait comment; past SLA chases the :req: task."""
    desk = Paperclip()
    pr = pull(
        user={"login": "human"},
        requested_reviewers=[{"login": REV_A_LOGIN}],
        updated_at="2026-12-20T00:00:00Z",
    )
    rows = [review("APPROVED", id=30, user={"login": REV_B_LOGIN})]
    target = mk(
        roster=_roster(ranked=(REV_B_ID,), out={REV_A_ID: "rev-a: rate limited"})
    )
    now = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)
    assert reconcile.reconcile(FakeGitProvider([pr], rows), desk, target, now) == {
        f"PR-6@{DEL_HEAD}": reconcile.WAITING
    }
    tracker = desk.one("PR-6")
    wait_comments = [
        text for text in desk.bodies(tracker["id"]) if "pending-review-wait" in text
    ]
    assert len(wait_comments) == 1
    assert reconcile.reconcile(FakeGitProvider([pr], rows), desk, target, now) == {
        f"PR-6@{DEL_HEAD}": reconcile.WAITING
    }
    assert len(desk.bodies(tracker["id"])) == 1

    free_target = mk(roster=_roster())
    late = datetime(2026, 12, 21, 12, 0, tzinfo=UTC)
    assert reconcile.reconcile(
        FakeGitProvider([pr], rows), desk, free_target, late
    ) == {f"PR-6@{DEL_HEAD}": "nudge"}
    req_task = desk.one(f"PR-6@{DEL_HEAD}:req:{REV_A_ID}")
    assert any("nudge" in text for text in desk.bodies(req_task["id"]))


def test_new_head_supersedes_old_pending_request_task():
    """Pushing a new commit closes any open :req: task for the previous head."""
    desk = Paperclip()
    old_pr = pull(
        user={"login": "human"},
        requested_reviewers=[{"login": REV_A_LOGIN}],
    )
    target = mk(roster=_roster())
    assert reconcile.reconcile(
        FakeGitProvider(
            [old_pr], [review("APPROVED", id=40, user={"login": REV_B_LOGIN})]
        ),
        desk,
        target,
        DEL_NOW,
    ) == {f"PR-6@{DEL_HEAD}": "open"}
    old_req = desk.one(f"PR-6@{DEL_HEAD}:req:{REV_A_ID}")
    assert old_req["status"] == "todo"

    new_head = "fedcba9876543210" * 2 + "fedcba98"
    new_pr = pull(
        head=new_head,
        user={"login": "human"},
        requested_reviewers=[{"login": REV_A_LOGIN}],
    )
    reconcile.reconcile(FakeGitProvider([new_pr], []), desk, target, DEL_NOW)
    assert old_req["status"] == "done"


def test_pending_request_sla_nudges_req_task_when_primary_still_open():
    """With primary still open for the approver, SLA nudge lands on the :req: task."""
    desk = Paperclip()
    pr_initial = pull(
        user={"login": "human"},
        requested_reviewers=[],
        updated_at="2026-12-20T00:00:00Z",
    )
    pr = pull(
        user={"login": "human"},
        requested_reviewers=[{"login": REV_A_LOGIN}],
        updated_at="2026-12-20T00:00:00Z",
    )
    target = mk(roster=_roster())
    assert reconcile.reconcile(
        FakeGitProvider([pr_initial], []),
        desk,
        target,
        datetime(2026, 12, 20, 0, 5, tzinfo=UTC),
    ) == {f"PR-6@{DEL_HEAD}": "open"}
    primary = desk.one(f"PR-6@{DEL_HEAD}")
    assert primary["status"] == "todo"
    assert primary["assigneeAgentId"] == REV_B_ID

    rows = [review("APPROVED", id=50, user={"login": REV_B_LOGIN})]
    late = datetime(2026, 12, 21, 12, 0, tzinfo=UTC)
    assert reconcile.reconcile(FakeGitProvider([pr], rows), desk, target, late) == {
        f"PR-6@{DEL_HEAD}": "nudge"
    }
    req_task = desk.one(f"PR-6@{DEL_HEAD}:req:{REV_A_ID}")
    assert any("nudge" in text for text in desk.bodies(req_task["id"]))
    assert not any("nudge" in text for text in desk.bodies(primary["id"]))


def test_cooling_pending_reviewer_past_sla_nudges_tracker_when_primary_done():
    """With primary done and no :req: task, SLA nudge lands on the PR tracker."""
    desk = Paperclip()
    pr = pull(
        user={"login": "human"},
        requested_reviewers=[{"login": REV_A_LOGIN}],
        updated_at="2026-12-20T00:00:00Z",
    )
    free_target = mk(roster=_roster())
    assert reconcile.reconcile(
        FakeGitProvider([pr], []),
        desk,
        free_target,
        datetime(2026, 12, 20, 0, 5, tzinfo=UTC),
    ) == {f"PR-6@{DEL_HEAD}": "open"}
    primary = desk.one(f"PR-6@{DEL_HEAD}")
    primary["status"] = "done"

    cooling_target = mk(
        roster=_roster(ranked=(REV_B_ID,), out={REV_A_ID: "rev-a: rate limited"})
    )
    rows = [review("APPROVED", id=51, user={"login": REV_B_LOGIN})]
    late = datetime(2026, 12, 21, 12, 0, tzinfo=UTC)
    assert reconcile.reconcile(
        FakeGitProvider([pr], rows), desk, cooling_target, late
    ) == {f"PR-6@{DEL_HEAD}": "nudge"}
    tracker = desk.one("PR-6")
    assert any("nudge" in text for text in desk.bodies(tracker["id"]))
    assert not any("nudge" in text for text in desk.bodies(primary["id"]))


def test_wake_pending_reuses_open_primary_assigned_to_requested_reviewer():
    """An open primary already assigned to rev_a is reused and respects busy state."""
    desk = Paperclip()
    pr = pull(
        user={"login": "human"},
        requested_reviewers=[{"login": REV_A_LOGIN}],
        updated_at="2026-12-20T00:00:00Z",
    )
    target = mk(roster=_roster(ranked=(REV_A_ID, REV_B_ID)))
    now = datetime(2026, 12, 20, 0, 5, tzinfo=UTC)
    assert reconcile.reconcile(FakeGitProvider([pr], []), desk, target, now) == {
        f"PR-6@{DEL_HEAD}": "open"
    }
    primary = desk.one(f"PR-6@{DEL_HEAD}")
    assert primary["assigneeAgentId"] == REV_A_ID
    req_key = f"campo-team/campo:PR-6@{DEL_HEAD}:req:{REV_A_ID}"
    rows = [review("APPROVED", id=52, user={"login": REV_B_LOGIN})]

    busy_target = mk(
        roster=_roster(ranked=(REV_A_ID, REV_B_ID)),
        busy_issues=frozenset({primary["id"]}),
    )
    assert reconcile.reconcile(FakeGitProvider([pr], rows), desk, busy_target, now) == {
        f"PR-6@{DEL_HEAD}": "deferred"
    }
    assert req_key not in desk.issues

    idle_target = mk(
        roster=_roster(ranked=(REV_A_ID, REV_B_ID)),
        busy_issues=frozenset({"unrelated-issue"}),
    )
    assert reconcile.reconcile(FakeGitProvider([pr], rows), desk, idle_target, now) == {
        f"PR-6@{DEL_HEAD}": "open"
    }
    assert req_key not in desk.issues
