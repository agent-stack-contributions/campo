"""Review 840: in-progress git operations hold unpublished work."""

import os
import shutil
import subprocess

import pytest

from control_plane.delivery import scratch
from tests.test_delivery_scratch import SLUG, commit, git, git_out, make, merged_fetch


def run(directory, *args, env=None):
    binary = shutil.which("git")
    assert binary is not None
    done = subprocess.run(  # noqa: S603 -- fixed git fixture command
        [binary, *args],
        cwd=directory,
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )
    return done.stdout.strip()


def test_paused_autostash_rebase_kept(tmp_path):
    origin = make(tmp_path, "origin")
    git(origin, "init", "-q", "-b", "main")
    head = commit(origin, "a.txt", "one\n", "one")
    run(tmp_path, "clone", "-q", str(origin), str(tmp_path / "pr-1"))
    checkout = tmp_path / "pr-1"
    git(checkout, "config", "user.name", "Test")
    git(checkout, "config", "user.email", "test@example.com")
    commit(origin, "a.txt", "one\ntwo\n", "two")
    git(checkout, "fetch", "-q", "origin")
    published = git_out(checkout, "rev-parse", "origin/main")
    assert published != head
    (checkout / "a.txt").write_text("one\ntwo\nedit-only-copy\n")
    editor = tmp_path / "editor.sh"
    editor.write_text('#!/bin/sh\nprintf "break\\n%s\\n" "$(cat "$1")" > "$1"\n')
    editor.chmod(0o755)
    env = {**os.environ, "GIT_SEQUENCE_EDITOR": str(editor)}
    run(checkout, "rebase", "-i", "--autostash", "origin/main", env=env)
    autostash = checkout / ".git" / "rebase-merge" / "autostash"
    assert autostash.is_file()
    assert git_out(checkout, "status", "--porcelain") == ""
    assert git_out(checkout, "stash", "list") == ""
    outcomes = scratch.sweep(
        tmp_path, fetch=merged_fetch(1, published), slug=SLUG, apply=True
    )
    assert checkout.exists()
    assert autostash.is_file()
    assert next(item for item in outcomes if item.number == 1).action == "kept"


@pytest.mark.parametrize(
    ("marker", "is_dir"),
    [
        ("rebase-apply", True),
        ("sequencer", True),
        ("MERGE_HEAD", False),
        ("MERGE_AUTOSTASH", False),
        ("CHERRY_PICK_HEAD", False),
        ("REVERT_HEAD", False),
    ],
)
def test_in_progress_marker_kept(tmp_path, marker, is_dir):
    checkout = make(tmp_path, "pr-1")
    git(checkout, "init", "-q")
    head = commit(checkout, "a.txt", "one\n", "one")
    target = checkout / ".git" / marker
    target.mkdir(parents=True) if is_dir else target.write_text(head + "\n")
    outcomes = scratch.sweep(
        tmp_path, fetch=merged_fetch(1, head), slug=SLUG, apply=True
    )
    assert checkout.exists()
    assert next(item for item in outcomes if item.number == 1).action == "kept"
