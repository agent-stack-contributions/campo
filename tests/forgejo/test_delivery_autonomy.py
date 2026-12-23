"""Real Forgejo 15 integration tests for delivery autonomy fixes."""

import time

from control_plane.clients.forgejo import ForgejoClient
from control_plane.delivery import merge
from control_plane.sandbox import organization, team
from control_plane.sandbox.handoff import git, seed
from control_plane.sandbox.services import Api

REPO = "delivery-autonomy"
SLUG = f"sample-studio/{REPO}"
ROUTE = f"/repos/{SLUG}"


def _prepare_repo(forge, tmp_path, monkeypatch):
    monkeypatch.setattr(team, "ORGANIZATION", "sample-studio")
    admin = Api(forge.origin)
    admin.authenticate("fixture-owner", forge.tokens["owner"])
    status, body = forge.api(
        "owner",
        "POST",
        "/orgs/sample-studio/repos",
        {
            "name": REPO,
            "private": True,
            "auto_init": True,
            "default_branch": "main",
        },
    )
    assert status == 201, body
    assert body["empty"] is False, body
    repo_url = f"{forge.origin}/{SLUG}.git"
    source = tmp_path / "source"
    forge.git("owner", "clone", repo_url, str(source))
    git(source, "config", "user.name", "Fixture")
    git(source, "config", "user.email", "fixture@example.test")
    for role in ("author", "reviewer", "verifier", "merger"):
        status, body = forge.api(
            "owner",
            "PUT",
            f"{ROUTE}/collaborators/fixture-{role}",
            {"permission": "write"},
        )
        assert status == 204, body
    # Protect `main` the same way Campo protects sandbox repositories.
    status, body = forge.api(
        "owner",
        "POST",
        f"{ROUTE}/branch_protections",
        {
            "rule_name": "main",
            "enable_push": False,
            "enable_status_check": True,
            "status_check_contexts": ["campo/check"],
            "required_approvals": 1,
            "block_on_rejected_reviews": True,
            "block_on_official_review_requests": True,
        },
    )
    assert status in (200, 201), body
    organization.protect(admin, REPO, owner="fixture-owner", merger="fixture-merger")
    return source


def _open_pr(forge, source, branch, content):
    git(source, "checkout", "-B", branch, "main")
    (source / "work.txt").write_text(content)
    git(source, "add", "work.txt")
    git(source, "commit", "-m", branch)
    head = seed(source, "HEAD", source.parent / f"{branch}.bundle")
    forge.git("author", "push", "-u", "origin", branch, cwd=source)
    status, pr = forge.api(
        "author",
        "POST",
        f"{ROUTE}/pulls",
        {"title": branch, "head": branch, "base": "main"},
    )
    assert status == 201, pr
    status, body = forge.api(
        "owner",
        "POST",
        f"{ROUTE}/statuses/{head}",
        {"state": "success", "context": "campo/check"},
    )
    assert status == 201, body
    for _ in range(60):
        status, current = forge.api("owner", "GET", f"{ROUTE}/pulls/{pr['number']}")
        assert status == 200, current
        if current["mergeable"]:
            return current, head
        time.sleep(0.5)
    raise AssertionError(
        {"reason": "Forgejo mergeability did not settle", "pr": current}
    )


def test_land_clears_inactive_requested_reviewer_on_real_forgejo(
    forge, tmp_path, monkeypatch
):
    """CAM-601: real DELETE /requested_reviewers + POST /merge using merger token."""
    source = _prepare_repo(forge, tmp_path, monkeypatch)
    pr, head = _open_pr(forge, source, "cam-601-cleanup", "one\n")
    pull_route = f"{ROUTE}/pulls/{pr['number']}"
    status, body = forge.api(
        "owner",
        "POST",
        f"{pull_route}/requested_reviewers",
        {"reviewers": ["fixture-reviewer", "fixture-verifier"]},
    )
    assert status in (200, 201), body
    status, body = forge.api(
        "reviewer",
        "POST",
        f"{pull_route}/reviews",
        {"event": "APPROVED", "commit_id": head, "body": "Looks good."},
    )
    assert status in (200, 201), body

    client = ForgejoClient(forge.origin, forge.tokens["merger"])
    conf = merge.Conf(SLUG, "co", "proj", "lead", enabled=True)
    got_head, result = merge.land(
        client, conf, pr, inactive_reviewers=frozenset({"fixture-verifier"})
    )
    assert got_head == head
    assert result == f"merged at {head}"


def test_land_after_same_reviewer_changes_then_approves_on_real_forgejo(
    forge, tmp_path, monkeypatch
):
    """CAM-603: verify real Forgejo 15 behavior on REQUEST_CHANGES then APPROVED."""
    source = _prepare_repo(forge, tmp_path, monkeypatch)
    pr, head = _open_pr(forge, source, "cam-603-supersede", "two\n")
    pull_route = f"{ROUTE}/pulls/{pr['number']}"
    status, body = forge.api(
        "reviewer",
        "POST",
        f"{pull_route}/reviews",
        {"event": "REQUEST_CHANGES", "commit_id": head, "body": "Fix typo."},
    )
    assert status in (200, 201), body
    status, body = forge.api(
        "reviewer",
        "POST",
        f"{pull_route}/reviews",
        {"event": "APPROVED", "commit_id": head, "body": "Resolved."},
    )
    assert status in (200, 201), body

    client = ForgejoClient(forge.origin, forge.tokens["merger"])
    conf = merge.Conf(SLUG, "co", "proj", "lead", enabled=True)
    got_head, result = merge.land(client, conf, pr)
    assert got_head == head
    assert result == f"merged at {head}"
