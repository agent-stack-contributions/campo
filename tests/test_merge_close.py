"""Closing a merged pull request's tracker and review tasks."""

from typing import Any

from control_plane.delivery import merge
from tests.test_autonomous_merge import (
    CONF,
    GREEN,
    HEAD,
    LEAD,
    NOW,
    OTHER,
    SAFE,
    Board,
    Forge,
    approval,
    pull,
)

OLD = "a" * 40


def stage() -> dict[str, Any]:
    """A fresh pending review stage: Paperclip clears it on close."""
    return {
        "stages": [
            {"type": "review", "participants": [{"type": "agent", "agentId": OTHER}]}
        ]
    }


def tracker_and_reviews(*ids):
    """A tracker with a pending review stage and one open review task per id."""
    board = Board()
    board.issues["tracker"] = {
        "id": "tracker-7",
        "projectId": "proj",
        "title": "Delivery PR #7: t",
        "description": (
            "Delivery tracker for pull request #7 of `campo-team/campo`. "
            "One task per head."
        ),
        "status": "in_progress",
        "executionPolicy": stage(),
        "executionState": {"status": "pending"},
        "returnAssignee": LEAD,
    }
    for issue_id in ids:
        board.issues[issue_id] = {
            "id": issue_id,
            "projectId": "proj",
            "parentId": "tracker-7",
            "title": f"Review PR #7 at {HEAD[:12]}",
            "description": "Review task.",
            "status": "in_review",
            "executionPolicy": stage(),
            "executionState": {"status": "pending"},
            "returnAssignee": LEAD,
        }
    return board


def test_a_merge_closes_a_reviewed_tracker_and_its_open_review_tasks():
    """A pending review stage must not leave a merged pull request's tasks open."""
    forge = Forge([pull()], [approval()], GREEN, SAFE)
    forge.main_statuses = GREEN
    board = tracker_and_reviews("review-7")
    board.issues["review-old"] = {
        "id": "review-old",
        "projectId": "proj",
        "parentId": "tracker-7",
        "title": f"Review PR #7 at {OLD[:12]}",
        "description": "Superseded review task.",
        "status": "done",
    }
    result = merge.run(forge, board, CONF, NOW)
    assert result == {f"PR-7@{HEAD}": f"merged at {HEAD}"}
    assert board.issues["tracker"]["status"] == "done"
    assert board.issues["tracker"]["executionPolicy"] is None
    assert board.issues["review-7"]["status"] == "done"
    assert board.issues["review-7"]["executionPolicy"] is None
    assert board.issues["review-old"]["status"] == "done"


class FailingBoard(Board):
    """A board whose PATCH to one issue raises, as a transport error would."""

    def __init__(self, fail_id):
        super().__init__()
        self.fail_id = fail_id

    def __call__(self, path, body=None, method=None):
        if method == "PATCH" and path.endswith(self.fail_id):
            raise RuntimeError(f"cannot close {self.fail_id}")
        return super().__call__(path, body, method)


def test_a_failing_child_does_not_stop_the_remaining_review_tasks():
    forge = Forge([pull()], [approval()], GREEN, SAFE)
    forge.main_statuses = GREEN
    board = FailingBoard("review-mid")
    board.issues.update(
        tracker_and_reviews("review-first", "review-mid", "review-last").issues
    )
    result = merge.run(forge, board, CONF, NOW)
    assert result[f"PR-7@{HEAD}"] == f"merged at {HEAD}"
    assert "review-mid" in result[f"PR-7@{HEAD}:tracker"]
    assert board.issues["tracker"]["status"] == "done"
    assert board.issues["review-first"]["status"] == "done"
    assert board.issues["review-mid"]["status"] == "in_review"
    assert board.issues["review-last"]["status"] == "done"
