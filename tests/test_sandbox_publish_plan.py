"""Exercise the local preview with real merges and a collected bare repository."""

import re
from dataclasses import replace
from pathlib import Path

import pytest

from control_plane.sandbox import handoff
from control_plane.sandbox.handoff import git
from control_plane.sandbox.publish_plan import Source, Target, preview


def commit(repo, message):
    git(repo, "add", "-A")
    git(repo, "commit", "--allow-empty", "-m", message)
    return git(repo, "rev-parse", "HEAD")


def merge(repo, number, branch="topic"):
    main = git(repo, "branch", "--show-current")
    git(repo, "switch", "-c", branch)
    head = commit(repo, "Private message")
    git(repo, "switch", main)
    subject = f"Merge pull request 'Private title' (#{number}) from {branch} into main"
    git(repo, "merge", "--no-ff", "-m", subject, branch)
    git(repo, "branch", "-d", branch)
    return Source(
        number, git(repo, "rev-parse", "HEAD"), head, "CAM-42: Add a file", 19
    )


@pytest.fixture
def repos(tmp_path):
    repo = tmp_path / "sandbox"
    repo.mkdir()
    git(repo, "init", "--initial-branch=main")
    git(repo, "config", "user.name", "Fixture")
    git(repo, "config", "user.email", "fixture@example.test")
    template = Path(".github/pull_request_template.md")
    (repo / template).parent.mkdir()
    (repo / template).write_bytes(template.read_bytes())
    base = commit(repo, "Import")
    upstream = tmp_path / "host"
    git(tmp_path, "clone", "--no-local", str(repo), str(upstream))
    git(upstream, "config", "user.name", "Fixture")
    git(upstream, "config", "user.email", "fixture@example.test")
    (repo / "earlier").write_text("First change")
    first = merge(repo, 1)
    return repo, first, Target(upstream, base), tmp_path / "preview.git"


def collect(repo, base):
    snapshot = repo.parent / "snapshot.git"
    bundle = repo.parent / "source.bundle"
    git(repo, "branch", "candidate")
    head = git(repo, "rev-parse", "HEAD")
    git(repo, "switch", "--detach")
    git(repo, "branch", "-f", "main", base)
    git(repo, "bundle", "create", str(bundle), handoff.BASE_REF, handoff.RESULT_REF)
    snapshot.mkdir()
    handoff.validate_bundle(bundle, base, head, snapshot)
    return snapshot


def test_preview_only_selected_merge_and_preserve_host(repos):
    repo, first, target, out = repos
    binary = b"binary\x00\xff"
    (repo / "new file").write_bytes(binary)
    second = merge(repo, 2)
    snapshot = collect(repo, target.base)
    host = target.checkout
    template = host / ".github/pull_request_template.md"
    template.write_text("Untrusted staged text")
    git(host, "add", ".")
    template.write_text("Untrusted working text")
    refs = git(host, "show-ref")
    index = (host / ".git/index").read_bytes()
    report = preview(snapshot, replace(second, description="Closes #19"), target, out)
    assert not report.hold
    assert report.history.parent == first.merge
    assert report.history.main == second.merge
    assert report.paths == ("new file",)
    assert report.title == "Add a file"
    assert "Add a file\n\nCloses #19" in report.body
    assert "## Checklist" in report.body
    assert "Untrusted" not in report.body
    assert out.stat().st_mode & 0o777 == 0o700
    assert git(out, "rev-parse", "HEAD") == report.commit
    assert git(out, "show", "-s", "--format=%P", "HEAD") == target.base
    assert git(out, "diff", "--name-only", target.base, "HEAD") == "new file"
    assert (
        git(out, "show", "HEAD:new file", raw=True).encode(errors="surrogateescape")
        == binary
    )
    assert git(host, "show-ref") == refs
    assert (host / ".git/index").read_bytes() == index
    assert template.read_text() == "Untrusted working text"
    assert git(snapshot, "show-ref", "--heads").count("refs/heads/") == 2


def test_cap_and_ambiguous_completion(repos):
    repo, first, target, out = repos
    (repo / "later").write_text("Later")
    merge(repo, 2)
    snapshot = collect(repo, target.base)
    source = replace(first, description="Do not use Closes #19")
    held = preview(snapshot, source, replace(target, max_bytes=0), out)
    assert "byte limit" in held.hold
    assert not out.exists()
    assert held.patch_bytes > 0
    below = replace(target, max_bytes=held.patch_bytes - 1)
    assert "byte limit" in preview(snapshot, source, below, out).hold
    assert not out.exists()
    report = preview(snapshot, source, replace(target, max_bytes=held.patch_bytes), out)
    assert report.commit
    assert report.paths == ("earlier",)
    assert "Part of #19" in report.body
    # Ignore the pull request template's own HTML guidance comment.
    rendered = re.sub(r"<!--.*?-->", "", report.body, flags=re.DOTALL)
    assert "Closes" not in rendered


def test_wrong_head_unrelated_merge_and_non_merge(repos):
    repo, first, target, out = repos
    git(repo, "switch", "-c", "side")
    (repo / "other").write_text("Other")
    unrelated = merge(repo, 3)
    git(repo, "switch", "main")
    git(repo, "merge", "--no-ff", "-m", "Bring in side branch", "side")
    snapshot = collect(repo, target.base)
    for source in (
        replace(first, head=target.base),
        unrelated,
        replace(first, merge=first.head),
        replace(first, number=4),
        replace(first, merge=target.base),
        replace(first, title="[Release train 3] Add file"),
    ):
        assert preview(snapshot, source, target, out).hold
        assert not out.exists()


@pytest.mark.parametrize(
    "kind", ["empty", "missing", "conflict", "applied", "sync", "link", "squash", "pin"]
)
def test_holds_leave_no_repository(repos, kind):
    repo, first, target, out = repos
    host = target.checkout
    if kind == "link":
        (repo / "link").symlink_to("earlier")
    if kind in {"missing", "conflict"}:
        (repo / "earlier").write_text("Changed again")
    if kind in {"applied", "conflict", "pin"}:
        (host / "earlier").write_text(
            "Different" if kind == "conflict" else "First change"
        )
        base = commit(host, "Upstream update")
        if kind != "pin":
            target = replace(target, base=base)
    if kind == "squash":
        source = replace(first, merge=commit(repo, "Squash"))
    elif kind in {"applied", "pin"}:
        source = first
    else:
        source = merge(repo, 2, "campo-sync/incoming" if kind == "sync" else "topic")
    snapshot = collect(repo, git(repo, "rev-parse", first.merge + "^"))
    report = preview(snapshot, source, target, out)
    assert report.hold
    assert not report.commit
    assert not out.exists()


def test_checklist_answers_replaced_in_body(repos):
    repo, first, target, out = repos
    snapshot = collect(repo, target.base)
    report = preview(snapshot, first, target, out)
    assert not report.hold
    assert (
        "- **Existing tools:** The operator still needs to list the tools considered."
        in report.body
    )
    assert (
        "- **Manual steps:** The operator still needs to confirm any setup steps."
        in report.body
    )
    assert (
        "- **Checks:** Local patch check only. No project tests ran in this preview."
        in report.body
    )


def test_unsupported_template_missing_checklist_label(repos):
    repo, first, target, out = repos
    host = target.checkout
    template = host / ".github/pull_request_template.md"
    template.write_text(
        "<!-- Describe the change in plain English. -->\n"
        "- **Existing tools:** foo\n"
        "- **Checks:** baz\n"
    )
    base = commit(host, "Drop Manual steps label")
    snapshot = collect(repo, git(repo, "rev-parse", first.merge + "^"))
    report = preview(snapshot, first, replace(target, base=base), out)
    assert "Unsupported upstream pull request template" in report.hold
    assert not out.exists()


def test_rejects_shallow_and_promisor_upstreams(repos, tmp_path):
    repo, first, target, out = repos
    snapshot = collect(repo, target.base)
    shallow = tmp_path / "shallow"
    git(tmp_path, "clone", "--depth=1", f"file://{target.checkout}", str(shallow))
    shallow_base = git(shallow, "rev-parse", "HEAD")
    shallow_report = preview(
        snapshot, first, replace(target, checkout=shallow, base=shallow_base), out
    )
    assert "complete local upstream" in shallow_report.hold
    assert not out.exists()
    git(target.checkout, "config", "remote.origin.promisor", "true")
    assert "complete local upstream" in preview(snapshot, first, target, out).hold
    assert not out.exists()


def test_rejects_existing_symlink_and_overlapping_destinations(repos, tmp_path):
    repo, first, target, out = repos
    snapshot = collect(repo, target.base)
    out.mkdir()
    assert "private destination" in preview(snapshot, first, target, out).hold
    link = tmp_path / "link.git"
    link.symlink_to(tmp_path / "missing-target")
    assert "private destination" in preview(snapshot, first, target, link).hold
    for bad in (
        snapshot / "preview.git",
        target.checkout / "preview.git",
    ):
        report = preview(snapshot, first, target, bad)
        assert "outside snapshot and upstream" in report.hold
        assert not bad.exists()
