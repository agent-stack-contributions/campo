"""Recognising Campo's own delivery issues from the rows Paperclip really returns."""

from typing import Any

from control_plane.delivery import board, recognition
from tests.test_delivery import (
    AGENT,
    HEAD,
    LEAD,
    OTHER,
    Paperclip,
    mk,
    pull,
    run,
    stamped,
)


def test_backfill_skips_own_tasks_from_real_shaped_rows():
    """Live issue rows carry no idempotencyKey and truncate long descriptions."""
    opened = (
        f"Pull request #6 of `campo-team/campo` is at commit `{HEAD}` "
        "and needs an independent review. Approve this exact commit, or "
        "request changes with the exact reason."
    )
    requested = (
        f"Pull request #6 of `campo-team/campo` is at commit `{HEAD}` "
        "and already has an independent approval, but your official Forgejo "
        "review request is still open and blocks merge."
    )
    rows = [
        {
            "id": "t",
            "projectId": "proj",
            "title": "Delivery PR #6: thing",
            "description": (
                "Delivery tracker for pull request #6 of `campo-team/campo`. "
                "One task per head."
            ),
            "status": "todo",
            "assigneeAgentId": AGENT,
        },
        {
            "id": "r1",
            "projectId": "proj",
            "parentId": "t",
            "title": f"Review PR #6 at {HEAD[:12]}",
            "description": (opened + "x" * 2000)[:1200],
            "status": "todo",
            "assigneeAgentId": OTHER,
        },
        {
            "id": "r2",
            "projectId": "proj",
            "parentId": "t",
            "title": f"Review PR #6 at {HEAD[:12]}",
            "description": (requested + "x" * 2000)[:1200],
            "status": "todo",
            "assigneeAgentId": OTHER,
        },
    ]
    calls = []

    def api(path, body=None, method=None):
        calls.append((path, body, method))
        if body is not None or path.startswith("/api/issues/"):
            raise AssertionError(f"backfill wrote to Campo's own task: {path}")
        return rows

    assert board.backfill(api, mk(lead=LEAD), AGENT, LEAD) == []
    assert [call for call in calls if call[2] == "PATCH"] == []


def test_backfill_stamps_an_ordinary_task_under_a_tracker():
    """Only Campo's own tasks are skipped, not everything below a tracker."""

    def child(issue_id, title, description):
        return {
            "id": issue_id,
            "projectId": "proj",
            "parentId": "t",
            "title": title,
            "description": description,
            "status": "todo",
            "assigneeAgentId": OTHER,
        }

    rows = [
        {
            "id": "t",
            "projectId": "proj",
            "title": "Delivery PR #6: thing",
            "description": recognition.TRACKER_PREFIX + "6 of `campo-team/campo`.",
            "status": "todo",
            "assigneeAgentId": OTHER,
        },
        child(
            "by-description",
            "Renamed by an agent",
            f"Pull request #6 of `campo-team/campo` is at commit `{HEAD}` "
            "and needs an independent review.",
        ),
        child("by-title", f"Review PR #6 at {HEAD[:12]}", "Edited by an agent."),
        child("ordinary", "Fix the failing docs check", "Run Vale and push once."),
    ]
    writes: dict[str, dict[str, Any]] = {}

    def api(path, body=None, method=None):
        if path.endswith("/live-runs"):
            return []
        if path.startswith("/api/issues/"):
            if method == "PATCH":
                writes.setdefault(path.rsplit("/", 1)[1], {}).update(body)
            return {"id": "ordinary", "executionPolicy": None}
        return rows

    assert board.backfill(api, mk(lead=LEAD), AGENT, LEAD) == ["ordinary"]
    assert list(writes) == ["ordinary"]
    assert writes["ordinary"]["executionPolicy"]["stages"][0]["participants"] == [
        {"type": "agent", "agentId": AGENT}
    ]


def test_backfill_leaves_the_reconcilers_own_issues_alone():
    """A head task carries its own stage; a tracker is not a review request.

    Paperclip drops idempotencyKey from issue rows, so recognition must not
    depend on it.
    """
    desk = Paperclip()
    target = mk(lead=LEAD)
    run(desk, [pull()], [], target)
    run(desk, [pull()], [], target)
    assert "executionPolicy" not in desk.one("PR-6")
    assert desk.one(f"PR-6@{HEAD}")["executionPolicy"]["stages"][0]["participants"] == [
        {"type": "agent", "agentId": AGENT}
    ]
    assert stamped(desk) == []


def test_recognition_requires_the_opening_campo_writes():
    """A phrase quoted later in an ordinary issue's text is not a review task."""
    opened = (
        f"Pull request #6 of `campo-team/campo` is at commit `{HEAD}` "
        "and needs an independent review. Approve this exact commit."
    )
    later = "Release notes.\n\n" + opened
    assert not recognition.is_review_task({"description": (later + "x" * 2000)[:1200]})
    assert not recognition.is_tracker(
        {"description": "See the delivery tracker for pull request #6."}
    )
    # An opening review task that later mentions the requested phrase is still
    # the ordinary review task, never a requested-reviewer task.
    quoted = {"description": opened + " The head already has an independent approval."}
    assert recognition.is_primary_review(quoted)
    assert not recognition.is_requested_review(quoted)
