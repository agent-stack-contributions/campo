"""Unit tests for fail-closed Paperclip reads and DELETE failure handling."""

import pytest

from control_plane.clients.http import ClientError
from control_plane.delivery import board, merge, reconcile
from tests.test_autonomous_merge import CONF, GREEN, HEAD, NOW, SAFE, Forge, approval
from tests.test_autonomous_merge import pull as merge_pull
from tests.test_delivery import AGENT, OTHER, Paperclip, pull, review, run
from tests.test_delivery import HEAD as DEL_HEAD


@pytest.mark.parametrize(
    "payload",
    [
        None,
        {"error": "timeout"},
        [None],
        [{"status": "paused"}],
        [
            {"id": "aaaaaaaa-1111-4222-8333-444444444444", "status": "idle"},
            {"status": "paused"},
        ],
    ],
)
def test_inactive_logins_returns_none_on_malformed_payloads(payload):
    """CAM-601: never treat malformed /agents envelopes or rows as all-active."""

    def api(path, body=None, method=None):
        if path.endswith("/agents"):
            return payload
        return []

    assert board.inactive_logins(api, "co") is None


@pytest.mark.parametrize(
    "payload",
    [
        None,
        {"error": "timeout"},
        [None],
        [{"status": "running", "issueId": "i1"}, None],
    ],
)
def test_busy_issues_returns_none_on_malformed_payloads(payload):
    """CAM-587: never treat malformed /live-runs envelopes or rows as idle."""

    def api(path, body=None, method=None):
        if path.endswith("/live-runs"):
            return payload
        return []

    assert board.busy_issues(api, "co") is None


def test_busy_issues_extracts_all_issue_id_fields_and_ignores_queued():
    """CAM-587: only `running` runs across the three Paperclip ID fields block."""

    def api(path, body=None, method=None):
        del body, method
        if path.endswith("/live-runs"):
            return [
                {"status": "running", "issueId": "direct"},
                {"status": "running", "nativeIssueId": "native"},
                {"status": "running", "contextSnapshot": {"issueId": "ctx"}},
                {"status": "queued", "issueId": "waiting"},
            ]
        return []

    assert board.busy_issues(api, "co") == frozenset({"direct", "native", "ctx"})


def test_mixed_malformed_agents_holds_merge_until_recovery():
    """CAM-601: mixed valid/malformed /agents list holds with zero DELETE/POST."""
    from tests.test_autonomous_merge import Board

    paused_a = "pc-aaaaaaaa111142228333444444444444"
    pr = merge_pull(requested_reviewers=[{"login": paused_a}])
    forge = Forge([pr], [approval("reviewer-a")], GREEN, SAFE)
    forge.main_statuses = GREEN
    desk = Board()

    state = {
        "agents": [
            {"id": paused_a[3:], "status": "idle"},
            {"status": "paused"},
        ]
    }

    def api(path, body=None, method=None):
        if path.endswith("/agents"):
            return state["agents"]
        return desk(path, body, method)

    held = merge.run(forge, api, CONF, NOW)
    assert held == {f"PR-7@{HEAD}": "held: cannot verify reviewer status in Paperclip"}
    assert not forge.deleted
    assert not forge.merged

    state["agents"] = [{"id": paused_a[3:], "status": "paused"}]
    merged = merge.run(forge, api, CONF, NOW)
    assert merged == {f"PR-7@{HEAD}": f"merged at {HEAD}"}
    assert forge.deleted
    assert forge.merged


def test_mixed_malformed_live_runs_defers_reconcile_until_recovery():
    """CAM-587: mixed valid/malformed /live-runs defers PATCH until clean read."""
    author_login = f"pc-{OTHER.replace('-', '')}"
    desk = Paperclip()
    pr = pull(user={"login": author_login})
    assert run(desk, [pr], []) == {f"PR-6@{DEL_HEAD}": "open"}
    tracker = desk.one("PR-6")
    tracker["assigneeAgentId"] = AGENT

    state: dict[str, object] = {"runs": [{"status": "idle", "issueId": "other"}, None]}

    def flaky(path, body=None, method=None):
        if path.split("?")[0].endswith("/live-runs"):
            return state["runs"]
        return desk(path, body, method)

    verdict_rows = [review("REQUEST_CHANGES", id=7, user={"login": "reviewer"})]
    assert run(flaky, [pr], verdict_rows) == {f"PR-6@{DEL_HEAD}": reconcile.DEFERRED}
    assert tracker["assigneeAgentId"] == AGENT

    state["runs"] = []
    assert run(flaky, [pr], verdict_rows) == {f"PR-6@{DEL_HEAD}": "changes-requested"}
    assert tracker["assigneeAgentId"] == OTHER


@pytest.mark.parametrize(
    ("merge_status", "expected"),
    [
        (200, f"merged at {HEAD}"),
        (405, "refused: HTTP 405"),
    ],
)
def test_land_swallows_delete_error_and_relies_on_forgejo_merge_gate(
    merge_status, expected
):
    """CAM-601: DELETE failure falls through safely to Forgejo's merge gate."""
    paused_b = "pc-bbbbbbbb111142228333444444444444"
    pr = merge_pull(requested_reviewers=[{"login": paused_b}])

    class FailingDeleteForge(Forge):
        def request(self, method, path, body=None):
            if method == "DELETE":
                raise ClientError("DELETE", path, 403)
            return super().request(method, path, body)

    forge = FailingDeleteForge(
        [pr], [approval("reviewer-a")], GREEN, SAFE, merge_status=merge_status
    )
    forge.main_statuses = GREEN
    head, result = merge.land(forge, CONF, pr, inactive_reviewers=frozenset({paused_b}))
    assert head == HEAD
    assert result == expected
    assert len(forge.merged) == 1


def test_mixed_verdicts_on_same_head_keeps_changes_requested():
    """A later APPROVED from reviewer B must not mask reviewer A's REQUEST_CHANGES."""
    from datetime import UTC, datetime

    from control_plane.delivery import states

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
    from datetime import timedelta

    from control_plane.delivery import pool, states
    from tests.test_delivery import NOW as DEL_NOW
    from tests.test_delivery import FakeGitProvider, mk

    rev_a_id = "aaaaaaaa-1111-4222-8333-444444444444"
    rev_b_id = "bbbbbbbb-1111-4222-8333-444444444444"
    rev_a_login = f"pc-{rev_a_id.replace('-', '')}"
    rev_b_login = f"pc-{rev_b_id.replace('-', '')}"
    desk = Paperclip()
    pr = pull(
        user={"login": "human"},
        requested_reviewers=[{"login": rev_a_login}, {"login": rev_b_login}],
    )
    roster = pool.Roster(
        pool="qa",
        members=(rev_a_id, rev_b_id),
        ranked=(rev_b_id, rev_a_id),
    )
    target = mk(roster=roster)
    # First reviewer B gets the primary task and approves the head.
    assert reconcile.reconcile(FakeGitProvider([pr], []), desk, target, DEL_NOW) == {
        f"PR-6@{DEL_HEAD}": "open"
    }
    primary = desk.one(f"PR-6@{DEL_HEAD}")
    assert primary["assigneeAgentId"] == rev_a_id
    primary["assigneeAgentId"] = rev_b_id
    primary["status"] = "done"

    rows = [review("APPROVED", id=20, user={"login": rev_b_login})]
    res = reconcile.reconcile(
        FakeGitProvider([pr], rows), desk, target, DEL_NOW + timedelta(minutes=5)
    )
    assert res == {f"PR-6@{DEL_HEAD}": "open"}
    # Primary completed task stays untouched; a dedicated :req: task wakes rev_a.
    assert primary["status"] == "done"
    req_task = desk.one(f"PR-6@{DEL_HEAD}:req:{rev_a_id}")
    assert req_task["assigneeAgentId"] == rev_a_id
    assert req_task["status"] == "todo"
    assert DEL_HEAD[:12] in req_task["title"]

    # Once rev_a approves the same head, no pending requested reviewers remain.
    rows.append(review("APPROVED", id=21, user={"login": rev_a_login}))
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
    from control_plane.delivery import states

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
    from datetime import UTC, datetime

    from control_plane.delivery import pool
    from tests.test_delivery import FakeGitProvider, mk

    rev_a_id = "aaaaaaaa-1111-4222-8333-444444444444"
    rev_b_id = "bbbbbbbb-1111-4222-8333-444444444444"
    rev_a_login = f"pc-{rev_a_id.replace('-', '')}"
    rev_b_login = f"pc-{rev_b_id.replace('-', '')}"
    desk = Paperclip()
    pr = pull(
        user={"login": "human"},
        requested_reviewers=[{"login": rev_a_login}],
        updated_at="2026-12-20T00:00:00Z",
    )
    rows = [review("APPROVED", id=30, user={"login": rev_b_login})]
    cooling_roster = pool.Roster(
        pool="qa",
        members=(rev_a_id, rev_b_id),
        ranked=(rev_b_id,),
        out={rev_a_id: "rev-a: rate limited"},
    )
    target = mk(roster=cooling_roster)
    now = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)
    assert reconcile.reconcile(FakeGitProvider([pr], rows), desk, target, now) == {
        f"PR-6@{DEL_HEAD}": reconcile.WAITING
    }
    tracker = desk.one("PR-6")
    wait_comments = [
        text for text in desk.bodies(tracker["id"]) if "pending-review-wait" in text
    ]
    assert len(wait_comments) == 1
    # Re-run stays coalesced.
    assert reconcile.reconcile(FakeGitProvider([pr], rows), desk, target, now) == {
        f"PR-6@{DEL_HEAD}": reconcile.WAITING
    }
    assert len(desk.bodies(tracker["id"])) == 1

    # Once available and past 1 SLA, opens :req: task and nudges on it.
    free_target = mk(
        roster=pool.Roster(
            pool="qa", members=(rev_a_id, rev_b_id), ranked=(rev_b_id, rev_a_id)
        )
    )
    late = datetime(2026, 12, 21, 12, 0, tzinfo=UTC)
    assert reconcile.reconcile(
        FakeGitProvider([pr], rows), desk, free_target, late
    ) == {f"PR-6@{DEL_HEAD}": "nudge"}
    req_task = desk.one(f"PR-6@{DEL_HEAD}:req:{rev_a_id}")
    assert any("nudge" in text for text in desk.bodies(req_task["id"]))


def test_new_head_supersedes_old_pending_request_task():
    """Pushing a new commit closes any open :req: task for the previous head."""
    from control_plane.delivery import pool
    from tests.test_delivery import NOW as DEL_NOW
    from tests.test_delivery import FakeGitProvider, mk

    rev_a_id = "aaaaaaaa-1111-4222-8333-444444444444"
    rev_b_id = "bbbbbbbb-1111-4222-8333-444444444444"
    rev_a_login = f"pc-{rev_a_id.replace('-', '')}"
    rev_b_login = f"pc-{rev_b_id.replace('-', '')}"
    desk = Paperclip()
    old_pr = pull(
        user={"login": "human"},
        requested_reviewers=[{"login": rev_a_login}],
    )
    target = mk(
        roster=pool.Roster(
            pool="qa", members=(rev_a_id, rev_b_id), ranked=(rev_b_id, rev_a_id)
        )
    )
    assert reconcile.reconcile(
        FakeGitProvider(
            [old_pr], [review("APPROVED", id=40, user={"login": rev_b_login})]
        ),
        desk,
        target,
        DEL_NOW,
    ) == {f"PR-6@{DEL_HEAD}": "open"}
    old_req = desk.one(f"PR-6@{DEL_HEAD}:req:{rev_a_id}")
    assert old_req["status"] == "todo"

    new_head = "fedcba9876543210" * 2 + "fedcba98"
    new_pr = pull(
        head=new_head,
        user={"login": "human"},
        requested_reviewers=[{"login": rev_a_login}],
    )
    reconcile.reconcile(FakeGitProvider([new_pr], []), desk, target, DEL_NOW)
    assert old_req["status"] == "done"


def test_pending_request_sla_nudges_req_task_when_primary_still_open():
    """With primary still open for the approver, SLA nudge lands on the :req: task."""
    from datetime import UTC, datetime

    from control_plane.delivery import pool
    from tests.test_delivery import FakeGitProvider, mk

    rev_a_id = "aaaaaaaa-1111-4222-8333-444444444444"
    rev_b_id = "bbbbbbbb-1111-4222-8333-444444444444"
    rev_a_login = f"pc-{rev_a_id.replace('-', '')}"
    rev_b_login = f"pc-{rev_b_id.replace('-', '')}"
    desk = Paperclip()
    pr_initial = pull(
        user={"login": "human"},
        requested_reviewers=[],
        updated_at="2026-12-20T00:00:00Z",
    )
    pr = pull(
        user={"login": "human"},
        requested_reviewers=[{"login": rev_a_login}],
        updated_at="2026-12-20T00:00:00Z",
    )
    target = mk(
        roster=pool.Roster(
            pool="qa", members=(rev_a_id, rev_b_id), ranked=(rev_b_id, rev_a_id)
        )
    )
    # First pass opens the primary review task for rev_b (still todo).
    assert reconcile.reconcile(
        FakeGitProvider([pr_initial], []),
        desk,
        target,
        datetime(2026, 12, 20, 0, 5, tzinfo=UTC),
    ) == {f"PR-6@{DEL_HEAD}": "open"}
    primary = desk.one(f"PR-6@{DEL_HEAD}")
    assert primary["status"] == "todo"
    assert primary["assigneeAgentId"] == rev_b_id

    # rev_b approves while primary is still open; past SLA, nudge targets :req: only.
    rows = [review("APPROVED", id=50, user={"login": rev_b_login})]
    late = datetime(2026, 12, 21, 12, 0, tzinfo=UTC)
    assert reconcile.reconcile(FakeGitProvider([pr], rows), desk, target, late) == {
        f"PR-6@{DEL_HEAD}": "nudge"
    }
    req_task = desk.one(f"PR-6@{DEL_HEAD}:req:{rev_a_id}")
    assert any("nudge" in text for text in desk.bodies(req_task["id"]))
    assert not any("nudge" in text for text in desk.bodies(primary["id"]))


def test_cooling_pending_reviewer_past_sla_nudges_tracker_when_primary_done():
    """With primary done and no :req: task, SLA nudge lands on the PR tracker."""
    from datetime import UTC, datetime

    from control_plane.delivery import pool
    from tests.test_delivery import FakeGitProvider, mk

    rev_a_id = "aaaaaaaa-1111-4222-8333-444444444444"
    rev_b_id = "bbbbbbbb-1111-4222-8333-444444444444"
    rev_a_login = f"pc-{rev_a_id.replace('-', '')}"
    rev_b_login = f"pc-{rev_b_id.replace('-', '')}"
    desk = Paperclip()
    pr = pull(
        user={"login": "human"},
        requested_reviewers=[{"login": rev_a_login}],
        updated_at="2026-12-20T00:00:00Z",
    )
    free_target = mk(
        roster=pool.Roster(
            pool="qa", members=(rev_a_id, rev_b_id), ranked=(rev_b_id, rev_a_id)
        )
    )
    assert reconcile.reconcile(
        FakeGitProvider([pr], []),
        desk,
        free_target,
        datetime(2026, 12, 20, 0, 5, tzinfo=UTC),
    ) == {f"PR-6@{DEL_HEAD}": "open"}
    primary = desk.one(f"PR-6@{DEL_HEAD}")
    primary["status"] = "done"

    cooling_target = mk(
        roster=pool.Roster(
            pool="qa",
            members=(rev_a_id, rev_b_id),
            ranked=(rev_b_id,),
            out={rev_a_id: "rev-a: rate limited"},
        )
    )
    rows = [review("APPROVED", id=51, user={"login": rev_b_login})]
    late = datetime(2026, 12, 21, 12, 0, tzinfo=UTC)
    assert reconcile.reconcile(
        FakeGitProvider([pr], rows), desk, cooling_target, late
    ) == {f"PR-6@{DEL_HEAD}": "nudge"}
    tracker = desk.one("PR-6")
    assert any("nudge" in text for text in desk.bodies(tracker["id"]))
    assert not any("nudge" in text for text in desk.bodies(primary["id"]))


def test_wake_pending_reuses_open_primary_assigned_to_requested_reviewer():
    """An open primary already assigned to rev_a is reused and respects busy state."""
    from datetime import UTC, datetime

    from control_plane.delivery import pool
    from tests.test_delivery import FakeGitProvider, mk

    rev_a_id = "aaaaaaaa-1111-4222-8333-444444444444"
    rev_b_id = "bbbbbbbb-1111-4222-8333-444444444444"
    rev_a_login = f"pc-{rev_a_id.replace('-', '')}"
    rev_b_login = f"pc-{rev_b_id.replace('-', '')}"
    desk = Paperclip()
    pr = pull(
        user={"login": "human"},
        requested_reviewers=[{"login": rev_a_login}],
        updated_at="2026-12-20T00:00:00Z",
    )
    target = mk(
        roster=pool.Roster(
            pool="qa", members=(rev_a_id, rev_b_id), ranked=(rev_a_id, rev_b_id)
        )
    )
    now = datetime(2026, 12, 20, 0, 5, tzinfo=UTC)
    assert reconcile.reconcile(FakeGitProvider([pr], []), desk, target, now) == {
        f"PR-6@{DEL_HEAD}": "open"
    }
    primary = desk.one(f"PR-6@{DEL_HEAD}")
    assert primary["assigneeAgentId"] == rev_a_id
    req_key = f"PR-6@{DEL_HEAD}:req:{rev_a_id}"
    rows = [review("APPROVED", id=52, user={"login": rev_b_login})]

    busy_target = mk(
        roster=pool.Roster(
            pool="qa", members=(rev_a_id, rev_b_id), ranked=(rev_a_id, rev_b_id)
        ),
        busy_issues=frozenset({primary["id"]}),
    )
    assert reconcile.reconcile(FakeGitProvider([pr], rows), desk, busy_target, now) == {
        f"PR-6@{DEL_HEAD}": "deferred"
    }
    assert req_key not in desk.issues

    idle_target = mk(
        roster=pool.Roster(
            pool="qa", members=(rev_a_id, rev_b_id), ranked=(rev_a_id, rev_b_id)
        ),
        busy_issues=frozenset({"unrelated-issue"}),
    )
    assert reconcile.reconcile(FakeGitProvider([pr], rows), desk, idle_target, now) == {
        f"PR-6@{DEL_HEAD}": "open"
    }
    assert req_key not in desk.issues
