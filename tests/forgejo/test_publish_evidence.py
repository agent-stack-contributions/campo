"""Verify publish_evidence against real Forgejo reviews, stale flags, and statuses."""

import time
from datetime import UTC, datetime, timedelta

from control_plane.clients.forgejo import ForgejoClient
from control_plane.sandbox import handoff
from control_plane.sandbox import publish_evidence as gate
from control_plane.sandbox import publish_plan as plan
from control_plane.sandbox.handoff import git

_SLUG = "sample-studio/example-project"
_ROUTE = f"/repos/{_SLUG}"


def _open_two_commit_pr(forge, tmp_path, branch):
    repo = tmp_path / branch
    forge.git("owner", "clone", f"{forge.origin}/{_SLUG}.git", str(repo))
    git(repo, "config", "user.name", "Fixture")
    git(repo, "config", "user.email", "fixture@example.test")
    base = git(repo, "rev-parse", "main")
    git(repo, "checkout", "-B", branch, "main")
    (repo / f"{branch}.txt").write_text("first\n")
    git(repo, "add", f"{branch}.txt")
    git(repo, "commit", "-m", f"{branch} first")
    first_head = git(repo, "rev-parse", "HEAD")
    forge.git("author", "push", "-u", "origin", branch, cwd=repo)
    status, pr = forge.api(
        "author",
        "POST",
        f"{_ROUTE}/pulls",
        {"title": branch, "head": branch, "base": "main"},
    )
    assert status == 201, pr
    return repo, base, first_head, pr["number"]


def _push_second_commit(forge, repo, branch):
    (repo / f"{branch}.txt").write_text("second\n")
    git(repo, "add", f"{branch}.txt")
    git(repo, "commit", "-m", f"{branch} second")
    second_head = git(repo, "rev-parse", "HEAD")
    forge.git("author", "push", "origin", branch, cwd=repo)
    return second_head


def _wait_for_push_sync(forge, number, expected_head):
    """Wait until Forgejo updates the pull head and marks older reviews stale."""
    # Forgejo processes PR head updates and MarkReviewsStale asynchronously after
    # git push; posting an approval before that finishes lets Forgejo mark the new
    # approval stale too. Poll up to 15 s (60 x 0.25 s) for both states to settle.
    pull, reviews = {}, []
    for _ in range(60):
        status_p, pull = forge.api("owner", "GET", f"{_ROUTE}/pulls/{number}")
        assert status_p == 200, pull
        status_r, reviews = forge.api(
            "owner", "GET", f"{_ROUTE}/pulls/{number}/reviews"
        )
        assert status_r == 200, reviews
        head_synced = (pull.get("head") or {}).get("sha") == expected_head
        stale_synced = all(
            r.get("stale") is True
            for r in reviews
            if r.get("state") == "REQUEST_CHANGES"
            and r.get("commit_id") != expected_head
        )
        if head_synced and stale_synced:
            return
        time.sleep(0.25)
    raise AssertionError(
        f"Forgejo did not sync PR #{number} to {expected_head}: "
        f"pull={pull!r}, reviews={reviews!r}"
    )


def _review(forge, number, role, event, commit_id):
    status, body = forge.api(
        role,
        "POST",
        f"{_ROUTE}/pulls/{number}/reviews",
        {"event": event, "commit_id": commit_id, "body": f"{event} on {commit_id[:8]}"},
    )
    assert status in (200, 201), body


def _post_check(forge, sha):
    status, body = forge.api(
        "verifier",
        "POST",
        f"{_ROUTE}/statuses/{sha}",
        {"context": "campo/check", "state": "success", "description": "ok"},
    )
    assert status == 201, body


def _merge_and_collect(forge, tmp_path, number, head, base):
    _post_check(forge, head)
    # Forgejo stores review submitted_at and pull merged_at at 1-second resolution;
    # wait past the current second so approval strictly precedes merge.
    time.sleep(1.1)
    status, merged = 0, {}
    for attempt in range(15):
        status, merged = forge.api(
            "merger",
            "POST",
            f"{_ROUTE}/pulls/{number}/merge",
            {"Do": "merge", "head_commit_id": head},
        )
        # Forgejo returns HTTP 405 "Please try again later" while finishing
        # async branch/PR mergeability checks right after a push.
        if status == 405 and "try again later" in str(merged).lower() and attempt < 14:
            time.sleep(1)
            continue
        break
    assert status == 200, merged
    status, pull = forge.api("owner", "GET", f"{_ROUTE}/pulls/{number}")
    assert status == 200
    assert pull["merged"] is True
    merge_sha = pull["merge_commit_sha"]
    _post_check(forge, merge_sha)
    snapshot = tmp_path / f"snapshot-{number}.git"
    forge.git("owner", "clone", "--bare", f"{forge.origin}/{_SLUG}.git", str(snapshot))
    main_sha = git(snapshot, "rev-parse", "refs/heads/main")
    git(snapshot, "update-ref", handoff.RESULT_REF, main_sha)
    git(snapshot, "update-ref", handoff.BASE_REF, base)
    return merge_sha, snapshot


def test_real_forgejo_stale_change_request_and_statuses(forge, tmp_path):
    """Real Forgejo marks older REQUEST_CHANGES stale on push without dismissing it."""
    for role in ("author", "reviewer", "verifier", "merger", "outsider"):
        status, body = forge.api(
            "owner",
            "PUT",
            f"{_ROUTE}/collaborators/fixture-{role}",
            {"permission": "write"},
        )
        assert status == 204, body

    client = ForgejoClient(forge.origin, forge.tokens["owner"])
    rules = gate.parse_config(
        {
            "repository": _SLUG,
            "reviewers": ["fixture-reviewer"],
            "verifier": "fixture-verifier",
        }
    )

    # Case 1: reviewer requests changes on commit 1, author pushes commit 2
    # (Forgejo marks it stale), reviewer approves commit 2 -> evidence passes.
    repo1, base1, first1, num1 = _open_two_commit_pr(forge, tmp_path, "pr-clear")
    _review(forge, num1, "reviewer", "REQUEST_CHANGES", first1)
    head1 = _push_second_commit(forge, repo1, "pr-clear")
    _wait_for_push_sync(forge, num1, head1)
    _review(forge, num1, "reviewer", "APPROVED", head1)
    merge1, snap1 = _merge_and_collect(forge, tmp_path, num1, head1, base1)
    now1 = datetime.now(UTC) + timedelta(minutes=1)
    assert (
        gate.evidence(
            client,
            rules,
            snap1,
            plan.History(
                plan.Source(num1, merge1, head1, "pr-clear", 1),
                base1,
            ),
            now1,
        )
        == gate.Evidence()
    )

    # Case 2: outsider requests changes on commit 1, author pushes commit 2
    # (Forgejo marks outsider's review stale, not dismissed), only reviewer
    # approves commit 2 -> evidence MUST hold ("another head").
    repo2, base2, first2, num2 = _open_two_commit_pr(forge, tmp_path, "pr-held")
    _review(forge, num2, "outsider", "REQUEST_CHANGES", first2)
    head2 = _push_second_commit(forge, repo2, "pr-held")
    _wait_for_push_sync(forge, num2, head2)
    status, reviews2 = forge.api("owner", "GET", f"{_ROUTE}/pulls/{num2}/reviews")
    assert status == 200
    assert any(
        r["state"] == "REQUEST_CHANGES"
        and r["commit_id"] == first2
        and not r["dismissed"]
        for r in reviews2
    ), reviews2
    _review(forge, num2, "reviewer", "APPROVED", head2)
    merge2, snap2 = _merge_and_collect(forge, tmp_path, num2, head2, base2)
    now2 = datetime.now(UTC) + timedelta(minutes=1)
    result = gate.evidence(
        client,
        rules,
        snap2,
        plan.History(
            plan.Source(num2, merge2, head2, "pr-held", 2),
            base2,
        ),
        now2,
    )
    assert "another head" in result.hold, result
