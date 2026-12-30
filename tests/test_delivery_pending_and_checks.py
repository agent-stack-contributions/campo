"""Tests for failed check jobs without campo/check and pending draft reopen notes."""

from control_plane.delivery import reconcile, review_tasks, routing, states
from tests.test_delivery import (
    AGENT,
    HEAD,
    NOW,
    OTHER,
    TARGET,
    FakeGitProvider,
    Paperclip,
    pull,
)


def _status(context: str, state: str, row_id: int) -> dict[str, object]:
    return {"context": context, "status": state, "id": row_id, "commit_id": HEAD}


def _review(
    review_id: int,
    state: str,
    login: str,
    commit_id: str,
    *,
    dismissed: bool = False,
) -> dict[str, object]:
    return {
        "id": review_id,
        "state": state,
        "user": {"login": login},
        "commit_id": commit_id,
        "dismissed": dismissed,
    }


def test_check_reports_failed_campo_check_job_when_summary_status_absent() -> None:
    statuses = [
        _status(
            "Campo check / Export the exact commit (pull_request_target)", "success", 1
        ),
        _status(
            "Campo check / Run the check on the offline lane (pull_request_target)",
            "failure",
            2,
        ),
        _status(
            "Campo check / Post campo/check and campo/docs on the exact commit "
            "(pull_request_target)",
            "pending",
            3,
        ),
    ]
    assert states.check(statuses, HEAD) == "failure"
    assert states.checks_pending(statuses, HEAD) is False


def test_check_ignores_unrelated_failing_status_and_pending_jobs() -> None:
    pending_only = [
        _status(
            "Campo check / Export the exact commit (pull_request_target)", "success", 1
        ),
        _status(
            "Campo check / Run the check on the offline lane (pull_request_target)",
            "pending",
            2,
        ),
        _status("external/unrelated-linter", "failure", 3),
    ]
    assert states.check(pending_only, HEAD) == ""
    assert states.checks_pending(pending_only, HEAD) is True


def test_pending_draft_review_id_picks_newest_matching_draft() -> None:
    reviews = [
        _review(10, "PENDING", f"pc-{AGENT.replace('-', '')}", HEAD),
        _review(12, "PENDING", f"pc-{AGENT.replace('-', '')}", HEAD),
        _review(15, "PENDING", f"pc-{OTHER.replace('-', '')}", HEAD),
        _review(20, "PENDING", f"pc-{AGENT.replace('-', '')}", "deadbeef"),
        _review(25, "PENDING", f"pc-{AGENT.replace('-', '')}", HEAD, dismissed=True),
    ]
    assert states.pending_draft_review_id(reviews, HEAD, AGENT) == 12
    assert states.pending_draft_review_id(reviews, HEAD, OTHER) == 15
    assert states.pending_draft_review_id(reviews, "unknown", AGENT) == 0


def test_reconcile_reopens_with_pending_draft_guidance() -> None:
    paperclip = Paperclip()
    pr_row = pull(244, HEAD)
    reviews = [_review(1296, "PENDING", f"pc-{AGENT.replace('-', '')}", HEAD)]
    statuses = [_status(states.CHECK, "success", 1)]
    git = FakeGitProvider([pr_row], reviews, statuses)
    first = reconcile.reconcile(git, paperclip, TARGET, now=NOW)
    assert first == {f"PR-244@{HEAD}": "open"}
    review_issue = next(
        row
        for row in paperclip.issues.values()
        if row["title"].startswith("Review PR #244")
    )
    assert '"event": "APPROVED"' in review_issue["description"]
    review_issue["status"] = "done"
    second = reconcile.reconcile(git, paperclip, TARGET, now=NOW)
    assert second == {f"PR-244@{HEAD}": "reopened"}
    comments = paperclip.comments[review_issue["id"]]
    assert any(
        "1296" in body and "PENDING" in body and "APPROVED" in body for body in comments
    )


def test_checklist_and_pending_reopen_note_mention_approved_event() -> None:
    assert '"event": "APPROVED"' in review_tasks.REVIEW_CHECKLIST
    assert callable(routing.wake_pending)
    assert review_tasks.pending_reopen_note([], HEAD, AGENT) == ""


def test_generic_then_draft_and_updated_draft_reopens_post_each_guidance() -> None:
    paperclip = Paperclip()
    pr_row = pull(244, HEAD)
    statuses = [_status(states.CHECK, "success", 1)]

    # Open and close with no draft -> generic reopen comment uses static stamp.
    assert reconcile.reconcile(
        FakeGitProvider([pr_row], [], statuses), paperclip, TARGET, now=NOW
    ) == {f"PR-244@{HEAD}": "open"}
    review_issue = next(
        row
        for row in paperclip.issues.values()
        if row["title"].startswith("Review PR #244")
    )
    review_issue["status"] = "done"
    assert reconcile.reconcile(
        FakeGitProvider([pr_row], [], statuses), paperclip, TARGET, now=NOW
    ) == {f"PR-244@{HEAD}": "reopened"}
    comments = paperclip.comments[review_issue["id"]]
    assert len(comments) == 1
    assert "still needs work" in comments[0]

    # New PENDING draft 1296 must not be dropped by the generic reopen stamp.
    review_issue["status"] = "done"
    draft_1296 = [_review(1296, "PENDING", f"pc-{AGENT.replace('-', '')}", HEAD)]
    assert reconcile.reconcile(
        FakeGitProvider([pr_row], draft_1296, statuses), paperclip, TARGET, now=NOW
    ) == {f"PR-244@{HEAD}": "reopened"}
    comments = paperclip.comments[review_issue["id"]]
    assert len(comments) == 2
    assert "1296" in comments[1]
    assert "APPROVED" in comments[1]

    # Same draft 1296 closed a second time stops reopening and alerts the lead once.
    review_issue["status"] = "done"
    assert reconcile.reconcile(
        FakeGitProvider([pr_row], draft_1296, statuses), paperclip, TARGET, now=NOW
    ) == {f"PR-244@{HEAD}": "waiting"}
    assert review_issue["status"] == "done"
    assert len(paperclip.comments[review_issue["id"]]) == 2
    tracker = next(
        row
        for row in paperclip.issues.values()
        if row["title"].startswith("Delivery PR #244")
    )
    assert any("no-verdict:" in body for body in paperclip.comments[tracker["id"]])

    # Newer PENDING draft 1305 posts fresh guidance under its own stamp.
    review_issue["status"] = "done"
    draft_1305 = [
        *draft_1296,
        _review(1305, "PENDING", f"pc-{AGENT.replace('-', '')}", HEAD),
    ]
    assert reconcile.reconcile(
        FakeGitProvider([pr_row], draft_1305, statuses), paperclip, TARGET, now=NOW
    ) == {f"PR-244@{HEAD}": "reopened"}
    comments = paperclip.comments[review_issue["id"]]
    assert len(comments) == 3
    assert "1305" in comments[2]
    assert "APPROVED" in comments[2]


def test_reconcile_wakes_pending_requested_reviewer_with_draft_guidance() -> None:
    paperclip = Paperclip()
    agent_login = f"pc-{AGENT.replace('-', '')}"
    other_login = f"pc-{OTHER.replace('-', '')}"
    pr_row = pull(
        245,
        HEAD,
        user={"login": "human"},
        requested_reviewers=[{"login": agent_login}],
    )
    reviews = [
        _review(100, "APPROVED", other_login, HEAD),
        _review(1296, "PENDING", agent_login, HEAD),
    ]
    statuses = [_status(states.CHECK, "success", 1)]
    git = FakeGitProvider([pr_row], reviews, statuses)

    first = reconcile.reconcile(git, paperclip, TARGET, now=NOW)
    assert first == {f"PR-245@{HEAD}": "open"}
    req_issue = next(
        row
        for row in paperclip.issues.values()
        if row["title"].startswith("Review PR #245")
    )
    assert req_issue["assigneeAgentId"] == AGENT
    assert "review request is still open" in req_issue["description"]

    req_issue["status"] = "done"
    second = reconcile.reconcile(git, paperclip, TARGET, now=NOW)
    assert second == {f"PR-245@{HEAD}": "reopened"}
    comments = paperclip.comments[req_issue["id"]]
    assert any(
        "1296" in body and "PENDING" in body and "APPROVED" in body for body in comments
    )
