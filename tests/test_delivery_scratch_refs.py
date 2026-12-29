"""Delivery scratch tests for tags, Unicode branch names, ignorecase, and clone safety."""

import os
import shutil
import subprocess

import pytest

from control_plane.delivery import scratch
from tests.test_delivery_scratch import SLUG, commit, git, git_out, make, merged_fetch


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


@pytest.mark.parametrize("branch", ["wip\u00a0x", "wip\u3000x", "wip\u2028"])
def test_unpushed_branch_with_unicode_whitespace_is_kept(tmp_path, branch):
    checkout = make(tmp_path, "pr-81")
    git(checkout, "init", "-q")
    head = commit(checkout, "a.txt", "one\n", "one")
    git(checkout, "checkout", "-qb", branch)
    (checkout / "a.txt").write_text("two\n")
    git(checkout, "add", "a.txt")
    git(checkout, "commit", "-qm", "unpushed")
    # HEAD back on the published branch, so only _check_refs can catch it.
    git(checkout, "checkout", "-q", "-")
    outcomes = scratch.sweep(
        tmp_path, fetch=merged_fetch(81, head), slug=SLUG, apply=True
    )
    assert checkout.exists()
    assert outcomes[0].action == "kept"
    assert "not published" in outcomes[0].reason


def test_published_branch_with_unicode_whitespace_is_removed(tmp_path):
    checkout = make(tmp_path, "pr-82")
    git(checkout, "init", "-q")
    head = commit(checkout, "a.txt", "one\n", "one")
    git(checkout, "branch", "wip\u00a0x", head)
    git(checkout, "branch", "wip\u2028", head)
    outcomes = scratch.sweep(
        tmp_path, fetch=merged_fetch(82, head), slug=SLUG, apply=True
    )
    assert not checkout.exists()
    assert outcomes[0].action == "removed"


def test_non_utf8_branch_name_keeps_copy_without_aborting(tmp_path):
    import shutil
    import subprocess

    checkout = make(tmp_path, "pr-84")
    git(checkout, "init", "-q")
    head = commit(checkout, "a.txt", "one\n", "one")
    binary = shutil.which("git")
    assert binary is not None
    subprocess.run(  # noqa: S603 -- fixed git fixture command, bytes name
        [binary, b"branch", b"bad\xffname", head.encode()],
        cwd=checkout,
        check=True,
    )
    outcomes = scratch.sweep(
        tmp_path, fetch=merged_fetch(84, head), slug=SLUG, apply=True
    )
    assert checkout.exists()
    assert outcomes[0].action == "kept"
    assert "unproven" in outcomes[0].reason


def test_ignorecase_untracked_case_variant_kept(tmp_path):
    checkout = make(tmp_path, "pr-1")
    git(checkout, "init", "-q")
    head = commit(checkout, "a.txt", "one\n", "one")
    git(checkout, "config", "core.ignorecase", "true")
    (checkout / "A.txt").write_text("only copy\n")
    outcomes = scratch.sweep(
        tmp_path, fetch=merged_fetch(1, head), slug=SLUG, apply=True
    )
    assert checkout.exists()
    assert (checkout / "A.txt").read_text() == "only copy\n"
    outcome = next(item for item in outcomes if item.number == 1)
    assert outcome.action == "kept"


def test_ignorecase_without_extra_file_removed(tmp_path):
    checkout = make(tmp_path, "pr-1")
    git(checkout, "init", "-q")
    head = commit(checkout, "a.txt", "one\n", "one")
    git(checkout, "config", "core.ignorecase", "true")
    outcomes = scratch.sweep(
        tmp_path, fetch=merged_fetch(1, head), slug=SLUG, apply=True
    )
    assert not checkout.exists()
    assert next(item for item in outcomes if item.number == 1).action == "removed"


@pytest.mark.parametrize("flag", ["--shared", "--reference"])
def test_alternates_borrower_keeps_source(tmp_path, flag):
    from tests.test_delivery_scratch import fake_fetch

    source = make(tmp_path, "pr-1")
    git(source, "init", "-q")
    head = commit(source, "a.txt", "one\n", "one")
    binary = shutil.which("git")
    assert binary is not None
    clone_args = ["clone", "-q"]
    if flag == "--reference":
        clone_args += ["--reference", str(source)]
    else:
        clone_args += [flag]
    clone_args += [str(source), str(tmp_path / "pr-2")]
    subprocess.run(  # noqa: S603 -- fixed git fixture command
        [binary, *clone_args], check=True, capture_output=True
    )
    borrower = tmp_path / "pr-2"
    commit(borrower, "b.txt", "borrower only\n", "borrower")
    fetch = fake_fetch(
        {
            1: {"state": "closed", "merged": True, "head": {"sha": head}},
            2: {"state": "open", "merged": False},
        }
    )
    outcomes = scratch.sweep(tmp_path, fetch=fetch, slug=SLUG, apply=True)
    assert source.exists()
    assert git_out(borrower, "log", "--oneline", "-1")
    assert next(item for item in outcomes if item.number == 1).action == "kept"


def test_plain_clone_does_not_keep_source(tmp_path):
    from tests.test_delivery_scratch import fake_fetch

    source = make(tmp_path, "pr-1")
    git(source, "init", "-q")
    head = commit(source, "a.txt", "one\n", "one")
    binary = shutil.which("git")
    assert binary is not None
    subprocess.run(  # noqa: S603 -- fixed git fixture command
        [binary, "clone", "-q", str(source), str(tmp_path / "pr-2")],
        check=True,
        capture_output=True,
    )
    fetch = fake_fetch(
        {
            1: {"state": "closed", "merged": True, "head": {"sha": head}},
            2: {"state": "open", "merged": False},
        }
    )
    outcomes = scratch.sweep(tmp_path, fetch=fetch, slug=SLUG, apply=True)
    assert not source.exists()
    assert next(item for item in outcomes if item.number == 1).action == "removed"


def test_relative_alternates_entry_keeps_source(tmp_path):
    from tests.test_delivery_scratch import fake_fetch

    source = make(tmp_path, "pr-1")
    git(source, "init", "-q")
    head = commit(source, "a.txt", "one\n", "one")
    binary = shutil.which("git")
    assert binary is not None
    subprocess.run(  # noqa: S603 -- fixed git fixture command
        [binary, "clone", "-q", str(source), str(tmp_path / "pr-2")],
        check=True,
        capture_output=True,
    )
    borrower = tmp_path / "pr-2"
    # Relative to the borrower's objects dir: ../../.. reaches the root.
    alternates = borrower / ".git" / "objects" / "info" / "alternates"
    alternates.parent.mkdir(parents=True, exist_ok=True)
    alternates.write_text("../../../pr-1/.git/objects\n")
    fetch = fake_fetch(
        {
            1: {"state": "closed", "merged": True, "head": {"sha": head}},
            2: {"state": "open", "merged": False},
        }
    )
    outcomes = scratch.sweep(tmp_path, fetch=fetch, slug=SLUG, apply=True)
    assert source.exists()
    assert next(item for item in outcomes if item.number == 1).action == "kept"


def test_grafts_file_keeps_unpushed_branch(tmp_path):
    checkout = make(tmp_path, "pr-1")
    git(checkout, "init", "-q")
    head = commit(checkout, "a.txt", "one\n", "one")
    base_branch = git_out(checkout, "rev-parse", "--abbrev-ref", "HEAD")
    git(checkout, "checkout", "-qb", "wip")
    wip = commit(checkout, "wip.txt", "wip only\n", "wip")
    git(checkout, "checkout", "-q", base_branch)
    info = checkout / ".git" / "info"
    info.mkdir(exist_ok=True)
    (info / "grafts").write_text(f"{head} {wip}\n")
    outcomes = scratch.sweep(
        tmp_path, fetch=merged_fetch(1, head), slug=SLUG, apply=True
    )
    assert checkout.exists()
    assert next(item for item in outcomes if item.number == 1).action == "kept"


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
