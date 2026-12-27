"""Review 820: audit/gitdir agreement, .git files, annotated tags."""

import os
import shutil
import subprocess

from control_plane.delivery import scratch
from tests.test_delivery_scratch import SLUG, commit, git, make, merged_fetch


def _filter_script(tmp_path, name, marker):
    script = tmp_path / name
    script.write_text(f"#!/bin/sh\ntouch {marker}\ncat\n")
    script.chmod(0o755)
    return script


def test_bare_shaped_checkout_with_git_entry_is_kept_without_filter(
    tmp_path, monkeypatch
):
    checkout = make(tmp_path, "pr-70")
    git(checkout, "init", "-q")
    head = commit(checkout, "a.txt", "one\n", "one")
    marker = tmp_path / "bare-shaped-filter-ran"
    script = _filter_script(tmp_path, "bare-shaped-filter.sh", marker)
    git(checkout, "config", "filter.x.clean", str(script))
    (checkout / ".git/info/attributes").write_text("* filter=x\n")
    (checkout / "a.txt").write_text("two\n")
    # Bare shape at the worktree root, alongside the real .git entry:
    # git uses .git/config, a bare-first audit would use ./config.
    (checkout / "HEAD").write_text("ref: refs/heads/main\n")
    (checkout / "config").write_text("")
    (checkout / "objects").mkdir()
    (checkout / "refs").mkdir()
    old = 1_000_000_000
    os.utime(checkout / "a.txt", (old, old))
    monkeypatch.setenv("CAMPO_MERGE_TOKEN", "dummy-secret")
    outcomes = scratch.sweep(
        tmp_path, fetch=merged_fetch(70, head), slug=SLUG, apply=True
    )
    assert not marker.exists()
    assert checkout.exists()
    by_number = {outcome.number: outcome for outcome in outcomes}
    assert by_number[70].action == "kept"
    assert "unproven" in by_number[70].reason


def test_git_file_with_trailing_space_gitdir_is_kept_without_filter(
    tmp_path, monkeypatch
):
    checkout = make(tmp_path, "pr-71")
    git(checkout, "init", "-q")
    head = commit(checkout, "a.txt", "one\n", "one")
    marker = tmp_path / "gitfile-filter-ran"
    script = _filter_script(tmp_path, "gitfile-filter.sh", marker)
    real_gitdir = checkout / "gd "
    shutil.move(str(checkout / ".git"), str(real_gitdir))
    decoy = checkout / "gd"
    decoy.mkdir()
    (decoy / "config").write_text("")
    # Trailing space is part of the directory name; git does not strip it.
    (checkout / ".git").write_text(f"gitdir: {real_gitdir}\n")
    with (real_gitdir / "config").open("a") as handle:
        handle.write(f'[filter "x"]\nclean = {script}\n')
    (real_gitdir / "info" / "attributes").write_text("* filter=x\n")
    (checkout / "a.txt").write_text("two\n")
    old = 1_000_000_000
    os.utime(checkout / "a.txt", (old, old))
    # Sanity: git really does resolve via the trailing-space gitdir.
    # (rev-parse, not status, so the filter does not run here.)
    binary = shutil.which("git")
    assert binary is not None
    done = subprocess.run(  # noqa: S603 -- fixed git sanity check
        [binary, "rev-parse", "--verify", "-q", "HEAD"],
        cwd=checkout,
        capture_output=True,
        text=True,
    )
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == head
    monkeypatch.setenv("CAMPO_MERGE_TOKEN", "dummy-secret")
    outcomes = scratch.sweep(
        tmp_path, fetch=merged_fetch(71, head), slug=SLUG, apply=True
    )
    assert not marker.exists()
    assert checkout.exists()
    by_number = {outcome.number: outcome for outcome in outcomes}
    assert by_number[71].action == "kept"
    assert "unproven" in by_number[71].reason


def test_annotated_tag_on_published_commit_is_kept(tmp_path):
    checkout = make(tmp_path, "pr-72")
    git(checkout, "init", "-q")
    head = commit(checkout, "a.txt", "one\n", "one")
    git(checkout, "tag", "-a", "-m", "release", "v1", head)
    outcomes = scratch.sweep(
        tmp_path, fetch=merged_fetch(72, head), slug=SLUG, apply=True
    )
    assert checkout.exists()
    assert outcomes[0].action == "kept"
    assert "not a commit" in outcomes[0].reason


def test_lightweight_tag_on_published_commit_is_removed(tmp_path):
    checkout = make(tmp_path, "pr-73")
    git(checkout, "init", "-q")
    head = commit(checkout, "a.txt", "one\n", "one")
    git(checkout, "tag", "v1", head)
    outcomes = scratch.sweep(
        tmp_path, fetch=merged_fetch(73, head), slug=SLUG, apply=True
    )
    assert not checkout.exists()
    assert outcomes[0].action == "removed"
