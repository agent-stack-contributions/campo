"""Classification, check-gating, stale-approval, and backfill tests for delivery."""

from urllib.parse import parse_qs, urlsplit

import pytest

from control_plane.delivery import board, heads, policy, reconcile, states
from tests.test_delivery import (
    AGENT,
    HEAD,
    LEAD,
    NOW,
    OLD,
    OTHER,
    TARGET,
    FakeGitProvider,
    Paperclip,
    pull,
    review,
    run,
)


def test_classify_is_what_routes_a_head_and_a_draft_is_never_offered():
    """`route_pull` runs `states.classify()`, and a draft is not offered for review."""
    desk = Paperclip()
    assert run(desk, [pull(draft=True)], []) == {f"PR-6@{HEAD}": states.DRAFT}
    assert desk.issues == {}
    assert [row for row in desk.sent if row[0] != "GET"] == []


def test_classify_reads_the_draft_flag_and_the_check_state():
    policy = states.Policy(AGENT, lead=LEAD)
    assert states.classify(pull(draft=True), [], [], policy, NOW).state == states.DRAFT
    bad = [{"context": "campo/check", "status": "error", "id": 9, "commit_id": HEAD}]
    verdict = states.classify(pull(), [review()], bad, policy, NOW)
    assert verdict.state == states.CHECK_FAILED
    assert verdict.reason


def test_a_failed_campo_check_on_an_approved_head_wakes_the_author():
    desk = Paperclip()
    target = reconcile.Target("campo-team/campo", "co", "proj", AGENT, lead=LEAD)
    author = {"login": "pc-" + AGENT.replace("-", "")}
    check = [
        {"context": "campo/check", "status": "failure", "id": 7, "commit_id": HEAD}
    ]
    result = reconcile.reconcile(
        FakeGitProvider([pull(user=author)], [review()], check), desk, target, NOW
    )
    assert result == {f"PR-6@{HEAD}": "check-failed"}
    assert desk.one("PR-6")["assigneeAgentId"] == AGENT
    assert f"campo-team/campo:PR-6@{HEAD}:land" not in desk.issues
    assert "campo/check" in desk.bodies(desk.one("PR-6")["id"])[0]


def test_a_running_check_on_an_approved_head_still_wakes_the_lead():
    """The check gates landing, not the verdict: campo-merge still waits for green."""
    desk = Paperclip()
    target = reconcile.Target("campo-team/campo", "co", "proj", AGENT, lead=LEAD)
    check = [
        {"context": "campo/check", "status": "pending", "id": 7, "commit_id": HEAD}
    ]
    result = reconcile.reconcile(
        FakeGitProvider([pull()], [review()], check), desk, target, NOW
    )
    assert result == {f"PR-6@{HEAD}": "approved"}


def test_stale_approval_ignores_the_authors_own_and_dismissed_reviews():
    """Only an independent, undismissed approval is a stale approval."""
    mine = review(commit=OLD, user={"login": "author"}, id=1)
    dismissed = review(commit=OLD, dismissed=True, id=2)
    theirs = review(commit=OLD, id=3)
    assert states.state([mine], HEAD, "author") == states.NEEDS_REVIEW
    assert states.state([dismissed], HEAD, "author") == states.NEEDS_REVIEW
    assert states.state([mine, dismissed], HEAD, "author") == states.NEEDS_REVIEW
    assert states.state([theirs], HEAD, "author") == states.STALE_APPROVAL


def test_the_reconciler_needs_no_read_user_scope():
    """Reviews name their author, so `GitProvider` never reads `/user`."""
    from control_plane.git_provider import GitProvider

    provider = FakeGitProvider([pull()], [])
    assert isinstance(provider, GitProvider)
    assert not hasattr(provider, "get_user")
    desk = Paperclip()
    assert reconcile.reconcile(provider, desk, TARGET, NOW) == {f"PR-6@{HEAD}": "open"}


def test_backfill_sets_both_policies_and_unblocks_in_review_transition():
    """Backfilled issues carry reviewPolicy + executionPolicy so in_review succeeds."""
    issue: dict[str, object] = {
        "id": "i99",
        "projectId": "proj",
        "title": "legacy task",
        "status": "in_progress",
        "assigneeAgentId": OTHER,
    }

    def can_move_to_in_review(row: dict[str, object]) -> bool:
        exec_pol = row.get("executionPolicy")
        stages = exec_pol.get("stages") if isinstance(exec_pol, dict) else None
        return (
            row.get("reviewPolicy") == policy.NOT_CREATOR
            and isinstance(stages, list)
            and any(
                s.get("type") == policy.REVIEW and s.get("participants") for s in stages
            )
        )

    assert not can_move_to_in_review(issue)
    desk = Paperclip()
    desk.issues["legacy"] = issue
    target = reconcile.Target("campo-team/campo", "co", "proj", AGENT, lead=LEAD)
    assert board.backfill(desk, target, AGENT, LEAD) == ["i99"]
    assert issue["reviewPolicy"] == policy.NOT_CREATOR
    assert can_move_to_in_review(issue)


def test_backfill_writes_only_what_an_issue_lacks():
    """The list hides stages, so the issue itself says what is missing."""
    own_stage = policy.stages(LEAD)
    base = {"projectId": "proj", "title": "t", "assigneeAgentId": OTHER}
    desk = Paperclip()
    desk.issues = {
        "complete": {
            **base,
            "id": "i1",
            "status": "todo",
            "reviewPolicy": "anyone",
            "executionPolicy": own_stage,
        },
        "no-stage": {
            **base,
            "id": "i2",
            "status": "blocked",
            "reviewPolicy": "not_creator",
        },
        "self-review": {
            **base,
            "id": "i3",
            "status": "in_progress",
            "reviewPolicy": "not_creator",
            "executionPolicy": policy.stages(OTHER),
        },
        "in-review": {**base, "id": "i4", "status": "in_review"},
        "closed": {**base, "id": "i5", "status": "done"},
    }
    target = reconcile.Target("campo-team/campo", "co", "proj", AGENT, lead=LEAD)
    assert board.backfill(desk, target, AGENT, LEAD) == ["i2", "i3"]
    default = {"executionPolicy": policy.stages(AGENT)}
    writes = [row for row in desk.sent if row[0] == "PATCH"]
    assert writes == [
        ("PATCH", "/api/issues/i2", {**default, "expectedExecutionPolicy": None}),
        (
            "PATCH",
            "/api/issues/i3",
            {**default, "expectedExecutionPolicy": policy.stages(OTHER)},
        ),
    ]
    reads = [row[1] for row in desk.sent if row[1].startswith("/api/issues/")]
    assert "/api/issues/i5" not in reads
    assert board.backfill(desk, target, AGENT, LEAD) == []


def test_board_listing_paginates_past_limit_and_enforces_page_bound(monkeypatch):
    """children() and backfill() walk every offset page and fail if PAGE_BOUND is hit."""
    monkeypatch.setattr(board, "LIMIT", 2)
    monkeypatch.setattr(board, "PAGE_BOUND", 4)
    all_issues = [
        {"id": f"i{n}", "projectId": "proj", "parentId": "p1", "assigneeAgentId": OTHER}
        for n in range(5)
    ]

    def paged_api(path, body=None, method="GET"):
        if method == "PATCH":
            return body
        if path.endswith("/live-runs"):
            return []
        if path.startswith("/api/issues/"):
            return next(row for row in all_issues if path.endswith("/" + row["id"]))
        q = parse_qs(urlsplit(path).query)
        offset = int(q.get("offset", ["0"])[0])
        limit = int(q.get("limit", ["2"])[0])
        return all_issues[offset : offset + limit]

    target = reconcile.Target("campo-team/campo", "co", "proj", AGENT, lead=LEAD)
    assert [r["id"] for r in board.children(paged_api, target, {"id": "p1"})] == [
        "i0",
        "i1",
        "i2",
        "i3",
        "i4",
    ]
    assert board.backfill(paged_api, target, AGENT, LEAD) == [
        "i0",
        "i1",
        "i2",
        "i3",
        "i4",
    ]

    # Exceeding PAGE_BOUND (4 * 2 = 8 items) raises loudly instead of truncating.
    monkeypatch.setattr(board, "PAGE_BOUND", 2)
    with pytest.raises(RuntimeError, match="exceeded 2 pages"):
        board.children(paged_api, target, {"id": "p1"})


def test_failing_docs_check_downgrades_green_primary_check():
    head = "a" * 40
    green_only = [
        {"id": 1, "context": states.CHECK, "status": "success", "commit_id": head}
    ]
    assert states.check(green_only, head) == "success"

    docs_pending = [
        *green_only,
        {"id": 2, "context": states.DOCS, "status": "pending", "commit_id": head},
    ]
    assert states.check(docs_pending, head) == "pending"

    docs_failed = [
        *docs_pending,
        {"id": 3, "context": states.DOCS, "status": "failure", "commit_id": head},
    ]
    assert states.check(docs_failed, head) == "failure"
    pr_row = {"head": {"sha": head}, "user": {"login": "dev"}}
    reviews = [{"commit_id": head, "state": "APPROVED", "user": {"login": "rev"}}]
    verdict = states.classify(pr_row, reviews, docs_failed, states.Policy(AGENT), NOW)
    assert verdict.state == states.CHECK_FAILED
    assert states.DOCS in verdict.reason

    docs_recovered = [
        *docs_failed,
        {"id": 4, "context": states.DOCS, "status": "success", "commit_id": head},
    ]
    assert states.check(docs_recovered, head) == "success"


def test_review_task_description_includes_adversarial_checklist():
    captured: list[dict[str, object]] = []

    def fake_api(path, body=None, method=None):
        del method
        if body is not None and path.endswith("/issues"):
            captured.append(body)
            return {"id": "rev-1", "status": "todo", **body}
        return []

    target = reconcile.Target("campo-team/campo", "co", "proj", AGENT, lead=LEAD)
    pull = {"number": 115, "user": {"login": "dev"}}
    task = heads.Head(pull, "b" * 40, {"id": "parent-1"})
    action, _ = board.provide(fake_api, target, task, AGENT)
    assert action == "open"
    desc = str(captured[0]["description"])
    assert "Failure modes and boundaries" in desc
    assert "Rationale for non-obvious limits and defaults" in desc
    assert "Real-path evidence and gates" in desc
