"""Walk real native pages; incomplete or overlapping grants must never pass admission."""

import pytest

from control_plane.clients.forgejo import ForgejoClient, paginate
from control_plane.sandbox import forge as sandbox_forge
from control_plane.sandbox.forge_repo import Repository
from control_plane.sandbox.handoff import git, seed
from control_plane.sandbox.services import Api


@pytest.mark.parametrize("forge", [{"page_cap": 50}, {"page_cap": 20}], indirect=True)
def test_complete_audit_covers_every_native_page(forge):
    status, settings = forge.api("owner", "GET", "/settings/api")
    assert status == 200
    cap = settings["max_response_items"]
    for number in range(cap + 1):
        status, body = forge.api(
            "owner",
            "POST",
            "/orgs/sample-studio/teams",
            {
                "name": f"pagination-{number}",
                "permission": "read",
                "units": ["repo.code"],
                "includes_all_repositories": False,
                "can_create_org_repo": False,
            },
        )
        assert status == 201, body
    status, teams = forge.api("owner", "GET", "/orgs/sample-studio/teams?limit=100")
    assert status == 200
    assert len(teams) == cap
    forge.policy()
    assert "changed=0 " in forge.policy()
    forge.events.append(
        {
            "case": "native-complete-pagination",
            "server_page_cap": cap,
            "requested_limit": 100,
            "first_page_count": len(teams),
            "total_organization_teams": cap + 5,
        }
    )


@pytest.mark.parametrize("forge", [{"page_cap": 2}], indirect=True)
def test_review_pagination_handles_hidden_draft_open_request_and_timeline(
    forge, tmp_path
):
    """Exercise Forgejo 15 review X-Total-Count, hidden PENDING drafts, and timelines."""
    slug = "sample-studio/example-project"
    route = f"/repos/{slug}"
    for role in ("author", "reviewer", "verifier", "merger"):
        status, body = forge.api(
            "owner",
            "PUT",
            f"{route}/collaborators/fixture-{role}",
            {"permission": "write"},
        )
        assert status == 204, body

    source = tmp_path / "source"
    forge.git("owner", "clone", f"{forge.origin}/{slug}.git", str(source))
    git(source, "config", "user.name", "Fixture")
    git(source, "config", "user.email", "fixture@example.test")
    git(source, "checkout", "-B", "pagination-review-timeline", "main")
    (source / "work.txt").write_text("line one\nline two\n")
    git(source, "add", "work.txt")
    git(source, "commit", "-m", "pagination-review-timeline")
    head = seed(source, "HEAD", source.parent / "pagination.bundle")
    forge.git(
        "author", "push", "-u", "origin", "pagination-review-timeline", cwd=source
    )

    status, pr = forge.api(
        "author",
        "POST",
        f"{route}/pulls",
        {
            "title": "pagination-review-timeline",
            "head": "pagination-review-timeline",
            "base": "main",
        },
    )
    assert status == 201, pr
    number = pr["number"]

    # 1. Open review requests (produce REQUEST_REVIEW markers and review_request events).
    status, body = forge.api(
        "owner",
        "POST",
        f"{route}/pulls/{number}/requested_reviewers",
        {"reviewers": ["fixture-reviewer", "fixture-verifier"]},
    )
    assert status in (200, 201), body

    # 2. Published approval from reviewer.
    status, approved = forge.api(
        "reviewer",
        "POST",
        f"{route}/pulls/{number}/reviews",
        {"event": "APPROVED", "commit_id": head, "body": "Approved."},
    )
    assert status in (200, 201), approved
    approved_id = approved["id"]

    # 3. Hidden PENDING draft review authored by verifier (no event field).
    status, draft = forge.api(
        "verifier",
        "POST",
        f"{route}/pulls/{number}/reviews",
        {
            "body": "Draft review",
            "commit_id": head,
            "comments": [
                {
                    "path": "work.txt",
                    "new_position": 1,
                    "body": "Draft line note",
                }
            ],
        },
    )
    assert status in (200, 201), draft
    assert draft["state"] == "PENDING", draft

    # 4. Extra issue comments so the timeline spans multiple 2-item pages.
    for actor, text in (("author", "First note."), ("owner", "Second note.")):
        status, comment = forge.api(
            actor,
            "POST",
            f"{route}/issues/{number}/comments",
            {"body": text},
        )
        assert status == 201, comment

    merger_client = ForgejoClient(forge.origin, forge.tokens["merger"])
    first = merger_client.request(
        "GET", f"{route}/pulls/{number}/reviews?page=1&limit=2"
    )
    assert first.status == 200
    total_header = int(first.headers["x-total-count"])
    reviews = paginate(merger_client, f"{route}/pulls/{number}/reviews", limit=2)
    assert total_header > len(reviews), (total_header, reviews)
    assert any(r["id"] == approved_id and r["state"] == "APPROVED" for r in reviews)
    assert any(r["state"] == "REQUEST_REVIEW" for r in reviews)
    assert all(r["state"] != "PENDING" for r in reviews)

    timeline = paginate(merger_client, f"{route}/issues/{number}/timeline", limit=2)
    assert len(timeline) >= 4, timeline
    assert any(
        e["type"] == "review" and e["review_id"] == approved_id for e in timeline
    )

    verifier_client = ForgejoClient(forge.origin, forge.tokens["verifier"])
    verifier_reviews = paginate(
        verifier_client, f"{route}/pulls/{number}/reviews", limit=2
    )
    assert any(r["state"] == "PENDING" for r in verifier_reviews)
    assert any(r["id"] == approved_id for r in verifier_reviews)

    merger_api = Api(forge.origin)
    merger_api.authenticate("fixture-merger", forge.tokens["merger"])
    repo = Repository(
        merger_api, "example-project", "pagination-check", owner="sample-studio"
    )
    assert sandbox_forge.approval(repo, pr, head) == "approved"

    forge.events.append(
        {
            "case": "native-review-timeline-pagination",
            "x_total_count": total_header,
            "merger_visible_reviews": len(reviews),
            "verifier_visible_reviews": len(verifier_reviews),
            "timeline_events": len(timeline),
        }
    )
