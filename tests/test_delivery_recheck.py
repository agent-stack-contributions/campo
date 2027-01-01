"""Check who gets a reminder when checks pass on a disputed commit."""

from datetime import timedelta

import pytest

from control_plane.delivery import pool, recognition, reconcile, states
from tests.test_delivery import (
    AGENT,
    COOLED,
    HEAD,
    LEAD,
    NOW,
    OLD,
    OTHER,
    TARGET,
    FakeGitProvider,
    Paperclip,
    mk,
    pull,
    review,
)


@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize("delay", [0, 60])
def test_green_after_changes_asks_original_reviewer_once_without_lifting_hold(
    delay, legacy
):
    desk = Paperclip()
    author = {"login": "pc-" + AGENT.replace("-", "")}
    reviewer = {"login": "pc-" + OTHER.replace("-", "")}
    objection = review(
        "REQUEST_CHANGES", user=reviewer, id=42, submitted_at=NOW.isoformat()
    )
    git = FakeGitProvider([pull(user=author)], [objection])
    stamp = (NOW + timedelta(seconds=delay)).isoformat()
    git.statuses = [
        {"context": states.CHECK, "status": "success", "created_at": stamp},
        {"context": states.DOCS, "status": "pending", "created_at": stamp},
    ]
    held = {f"PR-6@{HEAD}": states.CHANGES_REQUESTED}
    assert reconcile.reconcile(git, desk, TARGET, NOW) == held
    assert set(desk.issues) == {"campo-team/campo:PR-6"}
    git.statuses.append(
        {"context": states.DOCS, "status": "success", "id": 2, "created_at": stamp}
    )
    assert reconcile.reconcile(git, desk, TARGET, NOW) == held
    key = f"PR-6@{HEAD}:green:42"
    reminder = desk.one(key)
    assert recognition.is_review_task({"description": reminder["description"]})
    assert reminder["assigneeAgentId"] == OTHER
    assert reminder["parentId"] == desk.one("PR-6")["id"]
    assert desk.one("PR-6")["assigneeAgentId"] == AGENT
    reminder["status"] = "done"
    if legacy:
        # Simulate a closed reminder created before repository scoping.
        desk.issues[key] = desk.issues.pop(f"{TARGET.slug}:{key}")
        reminder["idempotencyKey"] = key
    assert reconcile.reconcile(git, desk, TARGET, NOW) == held
    assert reminder["status"] == "done"
    expected = key if legacy else f"{TARGET.slug}:{key}"
    assert set(desk.issues) == {"campo-team/campo:PR-6", expected}


@pytest.mark.parametrize(
    ("status", "commit", "stamp"),
    [
        ("pending", HEAD, "2026-12-09T12:01:00Z"),
        ("failure", HEAD, "2026-12-09T12:01:00Z"),
        ("success", OLD, "2026-12-09T12:01:00Z"),
        ("success", HEAD, "2026-12-09T13:59:00+02:00"),
        ("success", HEAD, None),
    ],
)
def test_no_reminder_without_new_green_result(status, commit, stamp):
    objection = review("REQUEST_CHANGES", id=42, submitted_at=NOW.isoformat())
    result = {
        "context": states.CHECK,
        "status": status,
        "commit_id": commit,
        "created_at": stamp,
    }
    assert not states.reviews_before_green(pull(), [objection], [result])


@pytest.mark.parametrize("reason", ["human", "inactive", "lookup_failed", "cooling"])
def test_skip_reviewer_who_cannot_receive_a_reminder(reason):
    desk = Paperclip()

    def api(path, body=None, method=None):
        if path.endswith("/agents"):
            if reason == "lookup_failed":
                raise OSError("Paperclip unavailable")
            if reason == "inactive":
                return [{"id": OTHER, "status": "paused"}]
        return desk(path, body, method)

    login = "human" if reason == "human" else "pc-" + OTHER.replace("-", "")
    target = (
        mk(pool.Roster("qa", (AGENT, OTHER), (AGENT,), COOLED))
        if reason == "cooling"
        else TARGET
    )
    author = {"login": "pc-" + AGENT.replace("-", "")}
    objection = review(
        "REQUEST_CHANGES", user={"login": login}, id=42, submitted_at=NOW.isoformat()
    )
    result = {
        "context": states.CHECK,
        "status": "success",
        "created_at": (NOW + timedelta(minutes=1)).isoformat(),
    }
    git = FakeGitProvider([pull(user=author)], [objection], [result])
    assert reconcile.reconcile(git, api, target, NOW) == {
        f"PR-6@{HEAD}": states.CHANGES_REQUESTED
    }
    assert set(desk.issues) == {"campo-team/campo:PR-6"}


def test_retry_after_second_reminder_fails_when_docs_pass_last():
    desk = Paperclip()
    objections = [
        review(
            "REQUEST_CHANGES",
            user={"login": "pc-" + agent.replace("-", "")},
            id=number,
            submitted_at=NOW.isoformat(),
        )
        for number, agent in [(42, OTHER), (43, LEAD)]
    ]
    statuses = [
        {
            "context": context,
            "status": "success",
            "created_at": (NOW + timedelta(seconds=offset)).isoformat(),
        }
        for context, offset in [(states.CHECK, -1), (states.DOCS, 1)]
    ]
    author = {"login": "pc-" + AGENT.replace("-", "")}
    git = FakeGitProvider([pull(user=author)], objections, statuses)
    prefix = f"campo-team/campo:PR-6@{HEAD}:green:"

    def fail_second(path, body=None, method=None):
        if (body or {}).get("idempotencyKey", "").startswith(prefix) and any(
            key.startswith(prefix) for key in desk.issues
        ):
            raise OSError("second reminder failed")
        return desk(path, body, method)

    assert reconcile.reconcile(git, fail_second, TARGET, NOW) == {
        f"PR-6@{HEAD}": "failed: second reminder failed"
    }
    tracker = desk.one("PR-6")["id"]
    assert len(desk.bodies(tracker)) == 1
    assert reconcile.reconcile(git, desk, TARGET, NOW) == {
        f"PR-6@{HEAD}": states.CHANGES_REQUESTED
    }
    assert set(desk.issues) == {"campo-team/campo:PR-6", prefix + "42", prefix + "43"}
    assert desk.one(prefix + "42")["assigneeAgentId"] == OTHER
    assert desk.one(prefix + "43")["assigneeAgentId"] == LEAD
    assert len(desk.bodies(tracker)) == 1
