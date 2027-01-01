"""Verify control_plane.git_provider.reading against real Forgejo API responses."""

import os

import pytest

from control_plane.git_provider.reading import Reader, ReadError
from control_plane.sandbox.handoff import git

_SLUG = "sample-studio/example-project"
_ROUTE = f"/repos/{_SLUG}"


@pytest.mark.parametrize("forge", [{"page_cap": 2}], indirect=True)
def test_real_forgejo_reader(forge, tmp_path):
    """Real Forgejo refs, annotated tags, commit checks, paged trees, refusals, PRs."""
    status, body = forge.api(
        "owner",
        "PUT",
        f"{_ROUTE}/collaborators/fixture-reviewer",
        {"permission": "write"},
    )
    assert status == 204, body

    repo = tmp_path / "repo"
    forge.git("owner", "clone", f"{forge.origin}/{_SLUG}.git", str(repo))
    git(repo, "config", "user.name", "Fixture")
    git(repo, "config", "user.email", "fixture@example.test")

    # Commit several files so Forgejo pages the tree with page_cap=2.
    nested = repo / "docs"
    nested.mkdir()
    for name in ("a.txt", "b.txt", "c.txt", "d.txt"):
        (nested / name).write_text(f"content-{name}\n")
    (nested / "lfs.bin").write_text(
        "version https://git-lfs.github.com/spec/v1\n"
        "oid sha256:" + "0" * 64 + "\nsize 10\n"
    )
    os.symlink("a.txt", nested / "link.txt")
    git(repo, "add", ".")
    git(repo, "commit", "-m", "Add fixture files")
    first_sha = git(repo, "rev-parse", "HEAD")
    git(repo, "tag", "-a", "v1-ann", "-m", "annotated fixture tag")

    # Second commit advances main so first_sha must be verified via commit history.
    (repo / "later.txt").write_text("later\n")
    git(repo, "add", "later.txt")
    git(repo, "commit", "-m", "Advance main")
    main_sha = git(repo, "rev-parse", "HEAD")
    forge.git("owner", "push", "origin", "main", "v1-ann", cwd=repo)

    # Create a branch and open a base-repo PR.
    git(repo, "checkout", "-B", "feature", "main")
    (repo / "pr.txt").write_text("proposal\n")
    git(repo, "add", "pr.txt")
    git(repo, "commit", "-m", "PR change")
    pr_sha = git(repo, "rev-parse", "HEAD")
    forge.git("owner", "push", "-u", "origin", "feature", cwd=repo)
    status, pr = forge.api(
        "owner",
        "POST",
        f"{_ROUTE}/pulls",
        {"title": "fixture PR", "head": "feature", "base": "main"},
    )
    assert status == 201, pr

    reader = Reader(
        "forgejo",
        forge.origin,
        _SLUG,
        forge.origin,
        forge.tokens["reviewer"],
    )

    # Named branch and annotated tag both resolve to the expected commits.
    listed = reader.list_files("main", "docs")
    assert listed["commit"] == main_sha
    assert {e["path"] for e in listed["entries"]} >= {
        "a.txt",
        "b.txt",
        "c.txt",
        "d.txt",
        "lfs.bin",
        "link.txt",
    }
    assert reader.list_files("v1-ann")["commit"] == first_sha

    # Commit verification finds both tip and recent ancestor on main.
    assert reader.list_files(main_sha)["commit"] == main_sha
    assert reader.list_files(first_sha)["commit"] == first_sha

    # File read returns exact tracked bytes.
    meta, data = reader.read_file("main", "docs/a.txt")
    assert meta["commit"] == main_sha
    assert data == b"content-a.txt\n"

    # Symlink and LFS pointer are refused.
    with pytest.raises(ReadError, match="links and submodules"):
        reader.read_file("main", "docs/link.txt")
    with pytest.raises(ReadError, match="LFS pointer"):
        reader.read_file("main", "docs/lfs.bin")

    # PR read resolves head commit and marks proposal metadata.
    pr_meta, pr_data = reader.read_file(f"pr:{pr['number']}", "pr.txt")
    assert pr_meta["commit"] == pr_sha
    assert pr_meta["pr"] == {
        "number": pr["number"],
        "head_repository": _SLUG,
        "fork": False,
    }
    assert pr_data == b"proposal\n"
