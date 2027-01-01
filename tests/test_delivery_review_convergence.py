"""Tests for check gating before review and change-request round escalation."""

from typing import Any

from control_plane.delivery import reconcile, review_tasks, states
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
)


def _target(max_rounds: int = states.DEFAULT_MAX_REVIEW_ROUNDS) -> reconcile.Target:
    return reconcile.Target(
        "campo-team/campo",
        "co",
        "proj",
        AGENT,
        lead=LEAD,
        max_review_rounds=max_rounds,
    )


def _rc(
    commit: str, rid: int, login: str = "pc-" + OTHER.replace("-", "")
) -> dict[str, Any]:
    return {
        "id": rid,
        "state": "REQUEST_CHANGES",
        "commit_id": commit,
        "submitted_at": f"2026-12-28T10:{rid:02d}:00Z",
        "user": {"login": login},
    }


def test_checks_pending_handles_empty_workflow_docs_settled_and_stale() -> None:
    assert not states.checks_pending([], HEAD)
    wf_pending = [
        {
            "id": 1,
            "context": "Campo check / Run the check on the offline lane",
            "status": "pending",
            "commit_id": HEAD,
        }
    ]
    assert states.checks_pending(wf_pending, HEAD)
    docs_pending = [
        {"id": 1, "context": states.CHECK, "status": "success", "commit_id": HEAD},
        {"id": 2, "context": states.DOCS, "status": "pending", "commit_id": HEAD},
    ]
    assert states.checks_pending(docs_pending, HEAD)
    green = [
        {"id": 1, "context": states.CHECK, "status": "success", "commit_id": HEAD},
        {"id": 2, "context": states.DOCS, "status": "success", "commit_id": HEAD},
    ]
    assert not states.checks_pending(green, HEAD)
    failed = [
        {"id": 1, "context": states.CHECK, "status": "failure", "commit_id": HEAD},
    ]
    assert not states.checks_pending(failed, HEAD)
    stale_pending = [
        {"id": 1, "context": states.CHECK, "status": "pending", "commit_id": OLD},
    ]
    assert not states.checks_pending(stale_pending, HEAD)


def test_reconcile_waits_for_pending_checks_without_opening_review_task() -> None:
    desk = Paperclip()
    pending = [
        {
            "id": 1,
            "context": "Campo check / Run the check on the offline lane",
            "status": "pending",
            "commit_id": HEAD,
        }
    ]
    result = reconcile.reconcile(
        FakeGitProvider([pull()], [], pending), desk, _target(), NOW
    )
    assert result == {f"PR-6@{HEAD}": states.CHECKS_PENDING}
    assert f"campo-team/campo:PR-6@{HEAD}" not in desk.issues


def test_reconcile_routes_failed_checks_on_unreviewed_head_to_author() -> None:
    desk = Paperclip()
    author = {"login": "pc-" + AGENT.replace("-", "")}
    failed = [
        {"id": 1, "context": states.CHECK, "status": "failure", "commit_id": HEAD}
    ]
    result = reconcile.reconcile(
        FakeGitProvider([pull(user=author)], [], failed), desk, _target(), NOW
    )
    assert result == {f"PR-6@{HEAD}": states.CHECK_FAILED}
    assert f"campo-team/campo:PR-6@{HEAD}" not in desk.issues
    assert desk.one("PR-6")["assigneeAgentId"] == AGENT
    assert "campo/check" in desk.bodies(desk.one("PR-6")["id"])[0]


def test_change_request_rounds_counts_distinct_independent_commits() -> None:
    author_login = "pc-" + AGENT.replace("-", "")
    revs = [
        _rc("1" * 40, 1),
        _rc("1" * 40, 2),  # duplicate on same commit = still 1 round
        _rc("2" * 40, 3),
        _rc("3" * 40, 4, login=author_login),  # author self-review ignored
        {
            **_rc("4" * 40, 5),
            "dismissed": True,
        },  # Forgejo dismisses on push; still counts
        review(commit="5" * 40, id=6),  # APPROVED ignored
        {**_rc("6" * 40, 7), "state": "COMMENT"},  # COMMENT ignored
        {**_rc("7" * 40, 8), "state": "PENDING"},  # PENDING ignored
    ]
    assert states.change_request_rounds(revs, author_login) == 3


def test_classify_escalates_with_dismissed_history_and_clears_on_approval() -> None:
    author = {"login": "pc-" + AGENT.replace("-", "")}
    policy = states.Policy(reviewer="qa", lead=LEAD, max_review_rounds=4)
    dismissed_history = [
        {**_rc("1" * 40, 1), "dismissed": True},
        {**_rc("2" * 40, 2), "dismissed": True},
        {**_rc("3" * 40, 3), "dismissed": True},
    ]
    escalated = states.classify(
        pull(user=author), [*dismissed_history, _rc(HEAD, 4)], [], policy, NOW
    )
    assert escalated.state == states.REVIEW_ESCALATED
    assert escalated.assignee == LEAD

    approved = states.classify(
        pull(user=author),
        [
            *dismissed_history,
            {**_rc("4" * 40, 4), "dismissed": True},
            review(commit=HEAD, id=5),
        ],
        [],
        policy,
        NOW,
    )
    assert approved.state == states.APPROVED


def test_supersede_closes_old_review_task_but_keeps_non_review_child() -> None:
    desk = Paperclip()
    assert reconcile.reconcile(
        FakeGitProvider([pull(head=OLD, user={"login": "human"})], [], []),
        desk,
        TARGET,
        NOW,
    ) == {f"PR-6@{OLD}": "open"}
    tracker = desk.one("PR-6")
    old_review = desk.one(f"PR-6@{OLD}")
    child = desk(
        "/api/companies/co/issues",
        {
            "title": "Arrange a disposable Lima guest check for PR #6",
            "description": "Operator check requested by the author.",
            "projectId": "proj",
            "parentId": tracker["id"],
            "status": "in_review",
            "idempotencyKey": "manual-check-6",
        },
    )
    before = len(desk.sent)
    assert reconcile.reconcile(
        FakeGitProvider([pull(head=HEAD, user={"login": "human"})], [], []),
        desk,
        TARGET,
        NOW,
    ) == {f"PR-6@{HEAD}": "open"}
    assert desk.one(f"PR-6@{OLD}")["id"] == old_review["id"]
    assert desk.one(f"PR-6@{OLD}")["status"] == "done"
    assert desk.issues["manual-check-6"]["status"] == "in_review"
    child_patches = [
        path
        for method, path, _ in desk.sent[before:]
        if method == "PATCH" and path == f"/api/issues/{child['id']}"
    ]
    assert child_patches == []


def test_reconcile_escalates_repeated_change_requests_to_lead_once() -> None:
    desk = Paperclip()
    author = {"login": "pc-" + AGENT.replace("-", "")}
    c1, c2, c3 = "1" * 40, "2" * 40, "3" * 40
    revs = [_rc(c1, 1), _rc(c2, 2), _rc(c3, 3), _rc(HEAD, 4)]
    green = [{"id": 1, "context": states.CHECK, "status": "success", "commit_id": HEAD}]
    provider = FakeGitProvider([pull(user=author)], revs, green)
    assert reconcile.reconcile(provider, desk, _target(max_rounds=4), NOW) == {
        f"PR-6@{HEAD}": states.REVIEW_ESCALATED
    }
    tracker = desk.one("PR-6")
    assert tracker["assigneeAgentId"] == LEAD
    assert any("review-rounds" in body for body in desk.bodies(tracker["id"]))
    assert not any(":green:" in key for key in desk.issues)

    # Second run is idempotent: no duplicate comment.
    before = len(desk.bodies(tracker["id"]))
    assert reconcile.reconcile(provider, desk, _target(max_rounds=4), NOW) == {
        f"PR-6@{HEAD}": states.REVIEW_ESCALATED
    }
    assert len(desk.bodies(tracker["id"])) == before


def test_escalation_respects_zero_limit_and_busy_deferral() -> None:
    author = {"login": "pc-" + AGENT.replace("-", "")}
    revs = [_rc("1" * 40, 1), _rc("2" * 40, 2), _rc("3" * 40, 3), _rc(HEAD, 4)]
    desk_zero = Paperclip()
    assert reconcile.reconcile(
        FakeGitProvider([pull(user=author)], revs, []),
        desk_zero,
        _target(max_rounds=0),
        NOW,
    ) == {f"PR-6@{HEAD}": states.CHANGES_REQUESTED}

    desk_busy = Paperclip()
    seeded = desk_busy(
        "/api/companies/co/issues",
        {
            "title": "Delivery PR #6: demo",
            "description": "Delivery tracker for pull request #6 of `campo-team/campo`.",
            "projectId": "proj",
            "assigneeAgentId": AGENT,
            "status": "todo",
            "idempotencyKey": "PR-6",
        },
    )
    busy_target = reconcile.Target(
        "campo-team/campo",
        "co",
        "proj",
        AGENT,
        lead=LEAD,
        busy_issues=frozenset({seeded["id"]}),
        max_review_rounds=4,
    )
    assert reconcile.reconcile(
        FakeGitProvider([pull(user=author)], revs, []), desk_busy, busy_target, NOW
    ) == {f"PR-6@{HEAD}": reconcile.DEFERRED}


def test_escalation_clears_once_a_later_commit_is_approved() -> None:
    desk = Paperclip()
    revs = [
        _rc("1" * 40, 1),
        _rc("2" * 40, 2),
        _rc("3" * 40, 3),
        _rc("4" * 40, 4),
        review(commit=HEAD, id=5),
    ]
    assert reconcile.reconcile(
        FakeGitProvider([pull()], revs, []), desk, _target(max_rounds=4), NOW
    ) == {f"PR-6@{HEAD}": states.APPROVED}


def test_review_checklist_includes_convergence_rule() -> None:
    assert "5. Converge without scope creep:" in review_tasks.REVIEW_CHECKLIST
