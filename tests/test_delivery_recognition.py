"""Recognising Campo's own delivery issues from the rows Paperclip really returns."""

from control_plane.delivery import board
from tests.test_delivery import AGENT, HEAD, LEAD, OTHER, mk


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
