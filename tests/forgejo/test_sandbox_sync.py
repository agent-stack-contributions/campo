"""Refresh an imported repository using its existing Forgejo gate."""

import json

import pytest

from control_plane.sandbox import forge as sandbox_forge
from control_plane.sandbox import organization, team
from control_plane.sandbox.handoff import git, seed
from control_plane.sandbox.services import Api


def prepare_import(forge, tmp_path, monkeypatch):
    source = tmp_path / "source"
    source.mkdir()
    git(source, "init", "--initial-branch=main")
    git(source, "config", "user.name", "Fixture")
    git(source, "config", "user.email", "fixture@example.test")
    git(source, "commit", "--allow-empty", "-m", "Original")
    bundle = tmp_path / "source.bundle"
    base = seed(source, "HEAD", bundle)
    api = Api(forge.origin)
    api.authenticate("fixture-owner", forge.tokens["owner"])
    repository = sandbox_forge.Repository(
        api, "sandbox-sync", "fixture", "sample-studio"
    )
    scratch = tmp_path / "import"
    scratch.mkdir()
    sandbox_forge.add(repository, scratch, base, bundle)
    monkeypatch.setattr(team, "ORGANIZATION", "sample-studio")
    organization.protect(api, "sandbox-sync", owner="fixture-owner")
    return source, bundle, base, repository


def test_sandbox_sync_merges_only_after_an_independent_approval(
    forge, tmp_path, monkeypatch
):
    source, bundle, base, repository = prepare_import(forge, tmp_path, monkeypatch)
    git(source, "commit", "--allow-empty", "-m", "Update")
    bundle.unlink()
    head = seed(source, "HEAD", bundle)
    refresh = tmp_path / "refresh"
    refresh.mkdir()
    proposed = sandbox_forge.sync(repository, refresh, base, (head, None), bundle)
    updated = "/repos/sample-studio/sandbox-sync"
    pull = f"{updated}/pulls/{proposed['number']}"
    assert proposed["head"] == head
    assert not proposed["merged"]
    assert (
        sandbox_forge.sync(repository, refresh, base, (head, None), bundle) == proposed
    )
    assert sandbox_forge.current_main(repository, refresh) == base
    assert (
        forge.api(
            "owner",
            "PUT",
            updated + "/collaborators/fixture-reviewer",
            {"permission": "write"},
        )[0]
        == 204
    )
    assert forge.api(
        "reviewer",
        "POST",
        pull + "/reviews",
        {"event": "REQUEST_CHANGES", "commit_id": head, "body": "Please revise."},
    )[0] in (200, 201)
    requested = sandbox_forge.sync(repository, refresh, base, (head, None), bundle)
    assert requested["review"] == "changes_requested"
    assert sandbox_forge.current_main(repository, refresh) == base
    closed_head = head
    git(source, "commit", "--allow-empty", "-m", "Corrected update")
    corrected_bundle = tmp_path / "corrected.bundle"
    head = seed(source, "HEAD", corrected_bundle)
    corrected = tmp_path / "corrected"
    corrected.mkdir()
    with pytest.raises(ValueError, match="close its Forgejo pull request"):
        sandbox_forge.sync(
            repository, corrected, base, (head, closed_head), corrected_bundle
        )
    assert forge.api("owner", "PATCH", pull, {"state": "closed"})[0] == 201
    assert sandbox_forge.sync(
        repository, refresh, base, (closed_head, None), bundle
    ) == {
        "merged": False,
        "closed": True,
        "head": closed_head,
    }
    proposed = sandbox_forge.sync(
        repository, corrected, base, (head, closed_head), corrected_bundle
    )
    new_pull = f"{updated}/pulls/{proposed['number']}"
    assert new_pull != pull
    assert forge.api("owner", "GET", pull)[1]["state"] == "closed"
    assert sandbox_forge.current_main(repository, corrected) == base
    pull = new_pull
    request = {"Do": "fast-forward-only", "head_commit_id": head}
    before_review, _ = forge.api("owner", "POST", pull + "/merge", request)
    assert before_review >= 400
    # The same reviewer first asks for changes, then approves: the later review
    # decides.
    assert forge.api(
        "reviewer",
        "POST",
        pull + "/reviews",
        {"event": "REQUEST_CHANGES", "commit_id": head, "body": "One more look."},
    )[0] in (200, 201)
    assert (
        sandbox_forge.sync(repository, corrected, base, (head, None), corrected_bundle)[
            "review"
        ]
        == "changes_requested"
    )
    assert forge.api(
        "reviewer", "POST", pull + "/reviews", {"event": "APPROVED", "commit_id": head}
    )[0] in (200, 201)
    writer_merge, _ = forge.api("reviewer", "POST", pull + "/merge", request)
    assert writer_merge >= 400
    assert sandbox_forge.current_main(repository, refresh) == base
    # The owner's next sync merges the approved pull request itself.
    synced = sandbox_forge.sync(
        repository, corrected, base, (head, None), corrected_bundle
    )
    assert synced == {"merged": True, "head": head, "number": proposed["number"]}
    assert forge.api("owner", "GET", pull)[1]["merged"] is True
    assert sandbox_forge.current_main(repository, corrected) == head
    assert sandbox_forge.sync(
        repository, corrected, base, (head, None), corrected_bundle
    ) == {"merged": True, "head": head}

    print(
        json.dumps(
            {
                "owner_before_review_http": before_review,
                "writer_after_review_http": writer_merge,
                "sync_after_review": synced,
                "main_after_merge": sandbox_forge.current_main(repository, corrected),
                "reviewed_head": head,
            }
        )
    )


def test_sandbox_sync_refuses_a_revision_without_the_recorded_base(
    forge, tmp_path, monkeypatch
):
    source, bundle, base, repository = prepare_import(forge, tmp_path, monkeypatch)
    git(source, "commit", "--allow-empty", "-m", "Recorded update")
    recorded = git(source, "rev-parse", "HEAD")
    git(source, "checkout", "--detach", base)
    git(source, "commit", "--allow-empty", "-m", "Divergent update")
    bundle.unlink()
    divergent = seed(source, "HEAD", bundle)
    other = tmp_path / "divergent"
    other.mkdir()
    with pytest.raises(ValueError, match="does not contain the imported base"):
        sandbox_forge.sync(repository, other, recorded, (divergent, None), bundle)
