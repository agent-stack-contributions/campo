"""Review 826: git must not discover a different git directory than audited."""

import os
import shutil

from control_plane.delivery import scratch
from tests.test_delivery_scratch import SLUG, commit, git, make, merged_fetch


def test_displaced_gitdir_filter_never_runs_and_copy_is_kept(tmp_path, monkeypatch):
    checkout = make(tmp_path, "pr-1")
    git(checkout, "init", "-q")
    head = commit(checkout, "a.txt", "one\n", "one")
    marker = tmp_path / "filter-ran"
    script = tmp_path / "filter.sh"
    script.write_text(f"#!/bin/sh\ntouch {marker}\ncat\n")
    script.chmod(0o755)
    # Move the real git directory's contents up into the checkout,
    # leaving .git/ holding only an empty config.
    for name in ("objects", "refs", "index"):
        shutil.move(str(checkout / ".git" / name), str(checkout / name))
    (checkout / ".git" / "config").write_text("")
    os.symlink("refs/heads/no-such-branch", checkout / "HEAD")
    (checkout / "config").write_text(
        "[core]\n\trepositoryformatversion = 0\n\tbare = false\n\tworktree = .\n"
        f'[filter "x"]\n\tclean = {script}\n'
    )
    (checkout / "info").mkdir()
    (checkout / "info" / "attributes").write_text("a.txt filter=x\n")
    old = 1_000_000
    os.utime(checkout / "a.txt", (old, old))
    monkeypatch.setenv("CAMPO_MERGE_TOKEN", "dummy-secret")
    outcomes = scratch.sweep(
        tmp_path, fetch=merged_fetch(1, head), slug=SLUG, apply=True
    )
    assert not marker.exists()
    assert checkout.exists()
    outcome = next(item for item in outcomes if item.number == 1)
    assert outcome.action == "kept"


def test_invalid_gitdir_does_not_discover_parent_repo(tmp_path):
    # Parent (the scratch root itself) is a clean, published repo.
    git(tmp_path, "init", "-q")
    head = commit(tmp_path, "a.txt", "one\n", "one")
    # pr-1 has only an empty .git/config; discovery would find the parent.
    checkout = make(tmp_path, "pr-1")
    (checkout / ".git").mkdir()
    (checkout / ".git" / "config").write_text("")
    outcomes = scratch.sweep(
        tmp_path, fetch=merged_fetch(1, head), slug=SLUG, apply=True
    )
    assert checkout.exists()
    outcome = next(item for item in outcomes if item.number == 1)
    assert outcome.action == "kept"
