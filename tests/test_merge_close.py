"""Closing a merged pull request's tracker and review tasks."""

from typing import Any

import pytest

from control_plane.clients.http import ClientError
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
    assert board.issues["review-7"]["executionPolicy"] == stage()
    assert board.issues["review-7"]["executionState"] is None
    assert board.issues["review-old"]["status"] == "done"


class FailingBoard(Board):
    """A board whose PATCH to one issue raises, as a transport error would."""

    def __init__(self, fail_id, error=None):
        super().__init__()
        self.fail_id = fail_id
        self.error = error or RuntimeError(f"cannot close {fail_id}")

    def __call__(self, path, body=None, method=None):
        if method == "PATCH" and path.endswith(self.fail_id):
            raise self.error
        return super().__call__(path, body, method)


@pytest.mark.parametrize(
    "error",
    [
        RuntimeError("cannot close"),
        ClientError("PATCH", "/api/issues/review-mid", 500),
        OSError("connection reset"),
    ],
    ids=["runtime", "client", "network"],
)
def test_a_failing_child_does_not_stop_the_remaining_review_tasks(error):
    forge = Forge([pull()], [approval()], GREEN, SAFE)
    forge.main_statuses = GREEN
    board = FailingBoard("review-mid", error)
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


class UnlistableBoard(Board):
    """A board that can't list the tasks under a tracker."""

    def __call__(self, path, body=None, method=None):
        if "parentId=tracker-7" in path:
            raise ClientError("GET", path, 500)
        return super().__call__(path, body, method)


def test_the_tracker_closes_even_if_its_review_tasks_cannot_be_listed():
    forge = Forge([pull()], [approval()], GREEN, SAFE)
    forge.main_statuses = GREEN
    board = UnlistableBoard()
    board.issues.update(tracker_and_reviews("review-7").issues)
    result = merge.run(forge, board, CONF, NOW)
    assert "review tasks of tracker-7" in result[f"PR-7@{HEAD}:tracker"]
    assert board.issues["tracker"]["status"] == "done"
    assert board.issues["review-7"]["status"] == "in_review"


@pytest.mark.parametrize("busy", ["tracker", "review-7"])
def test_deferred_merge_close_retries_once_without_an_open_pull(busy, capsys):
    forge = Forge([pull()], [approval()], GREEN, SAFE)
    forge.main_statuses = GREEN
    board = tracker_and_reviews("review-7")
    issue = board.issues[busy]
    issue["activeRun"] = {"status": "running"}
    patches = []

    def api(path, body=None, method=None):
        if method == "PATCH":
            patches.append(path)
        return board(path, body, method)

    assert merge.run(forge, api, CONF, NOW) == {f"PR-7@{HEAD}": f"merged at {HEAD}"}
    assert "deferred_writes=1" in capsys.readouterr().err
    assert issue["status"] != "done"
    assert len(patches) == 1
    del issue["activeRun"]

    later = AfterMerge([], [], GREEN, SAFE)
    later.main_statuses = GREEN
    assert merge.run(later, api, CONF, NOW) == {}
    assert issue["status"] == "done"
    assert merge.run(later, api, CONF, NOW) == {}
    assert sorted(patches) == ["/api/issues/review-7", "/api/issues/tracker-7"]
    assert not later.merged


class AfterMerge(Forge):
    landed = pull(merged=True)

    def call(self, path, body=None, method=None):
        if path.endswith("/pulls/7"):
            return self.landed
        return super().call(path, body, method)


@pytest.mark.parametrize(
    "landed", [pull(merged=False), pull(merged=True, head={"sha": OLD})]
)
def test_retry_requires_forge_confirmation_of_the_recorded_head(landed):
    board = tracker_and_reviews("review-7")
    board.comments["/api/issues/tracker-7/comments"] = [
        {"body": f"<!-- campo:delivery:PR-7@{HEAD}:merged -->"}
    ]
    forge = AfterMerge([], [], GREEN, SAFE)
    forge.landed = landed
    forge.main_statuses = GREEN
    assert merge.run(forge, board, CONF, NOW) == {}
    assert board.issues["tracker"]["status"] == "in_progress"
    assert board.issues["review-7"]["status"] == "in_review"


@pytest.mark.parametrize("bad", ["tracker-7", "tracker-7/comments", "review-7"])
def test_malformed_retry_read_does_not_abort_merge_pass(bad):
    board = tracker_and_reviews("review-7")
    board.comments["/api/issues/tracker-7/comments"] = [
        {"body": f"<!-- campo:delivery:PR-7@{HEAD}:merged -->"}
    ]
    forge = AfterMerge([], [], GREEN, SAFE)
    forge.main_statuses = GREEN

    def api(path, body=None, method=None):
        if path == f"/api/issues/{bad}":
            if bad.endswith("comments"):
                return [None]
            return {} if bad == "review-7" else None
        return board(path, body, method)

    result = merge.run(forge, api, CONF, NOW)
    assert result["retry:" + bad.split("/")[0]].startswith("failed:")
    assert board.issues["review-7"]["status"] == "in_review"


def test_retry_closes_deferred_review_task_with_edited_title():
    board = tracker_and_reviews("review-7")
    board.issues["review-7"]["title"] = "Follow-up notes"
    board.issues["review-7"]["description"] = (
        f"Pull request #7 of `campo-team/campo` is at commit `{HEAD}` and "
        "needs an independent review."
    )
    board.comments["/api/issues/tracker-7/comments"] = [
        {"body": f"<!-- campo:delivery:PR-7@{HEAD}:merged -->"}
    ]
    forge = AfterMerge([], [], GREEN, SAFE)
    forge.main_statuses = GREEN
    assert merge.run(forge, board, CONF, NOW) == {}
    assert board.issues["tracker"]["status"] == "done"
    assert board.issues["review-7"]["status"] == "done"
