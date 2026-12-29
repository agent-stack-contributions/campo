"""Delivery scratch tests for git config audits, bare/displaced gitdirs, and root paths."""

import os
import shutil
from pathlib import Path

import pytest

from control_plane.delivery import scratch
from control_plane.delivery.scratch_config import _config_key_allowed
from tests.test_delivery_scratch import SLUG, commit, git, git_out, make, merged_fetch


def test_filter_clean_script_never_runs_and_copy_is_kept(tmp_path, monkeypatch):
    checkout = make(tmp_path, "pr-40")
    git(checkout, "init", "-q")
    head = commit(checkout, "a.txt", "one\n", "one")
    marker = tmp_path / "filter-ran"
    script = tmp_path / "filter.sh"
    script.write_text(f"#!/bin/sh\ntouch {marker}\ncat\n")
    script.chmod(0o755)
    git(checkout, "config", "filter.x.clean", str(script))
    (checkout / ".git/info/attributes").write_text("* filter=x\n")
    (checkout / "a.txt").write_text("two\n")
    monkeypatch.setenv("CAMPO_MERGE_TOKEN", "dummy-secret")
    outcomes = scratch.sweep(
        tmp_path, fetch=merged_fetch(40, head), slug=SLUG, apply=True
    )
    assert not marker.exists()
    assert checkout.exists()
    by_number = {outcome.number: outcome for outcome in outcomes}
    assert by_number[40].action == "kept"
    assert "allowlist" in by_number[40].reason


def test_include_path_in_config_keeps_copy(tmp_path):
    checkout = make(tmp_path, "pr-41")
    git(checkout, "init", "-q")
    head = commit(checkout, "a.txt", "one\n", "one")
    git(checkout, "config", "include.path", str(tmp_path / "other.gitconfig"))
    outcomes = scratch.sweep(
        tmp_path, fetch=merged_fetch(41, head), slug=SLUG, apply=True
    )
    assert checkout.exists()
    assert outcomes[0].action == "kept"
    assert "allowlist" in outcomes[0].reason


def test_assume_unchanged_modified_file_is_kept(tmp_path):
    checkout = make(tmp_path, "pr-42")
    git(checkout, "init", "-q")
    head = commit(checkout, "a.txt", "one\n", "one")
    (checkout / "a.txt").write_text("modified\n")
    git(checkout, "update-index", "--assume-unchanged", "a.txt")
    outcomes = scratch.sweep(
        tmp_path, fetch=merged_fetch(42, head), slug=SLUG, apply=True
    )
    assert checkout.exists()
    assert outcomes[0].action == "kept"
    assert "assume-unchanged" in outcomes[0].reason


def test_skip_worktree_modified_file_is_kept(tmp_path):
    checkout = make(tmp_path, "pr-43")
    git(checkout, "init", "-q")
    head = commit(checkout, "a.txt", "one\n", "one")
    (checkout / "a.txt").write_text("modified\n")
    git(checkout, "update-index", "--skip-worktree", "a.txt")
    outcomes = scratch.sweep(
        tmp_path, fetch=merged_fetch(43, head), slug=SLUG, apply=True
    )
    assert checkout.exists()
    assert outcomes[0].action == "kept"
    assert "skip-worktree" in outcomes[0].reason


def test_ignored_file_is_kept(tmp_path):
    checkout = make(tmp_path, "pr-44")
    git(checkout, "init", "-q")
    head = commit(checkout, "a.txt", "one\n", "one")
    with (checkout / ".git/info/exclude").open("a") as handle:
        handle.write("notes.txt\n")
    (checkout / "notes.txt").write_text("only copy\n")
    outcomes = scratch.sweep(
        tmp_path, fetch=merged_fetch(44, head), slug=SLUG, apply=True
    )
    assert checkout.exists()
    assert outcomes[0].action == "kept"
    assert "ignored" in outcomes[0].reason


def test_deinited_submodule_under_git_modules_is_kept(tmp_path):
    source = tmp_path / "source-sub"
    source.mkdir()
    git(source, "init", "-q")
    commit(source, "s.txt", "sub\n", "sub")
    checkout = make(tmp_path, "pr-45")
    git(checkout, "init", "-q")
    commit(checkout, "a.txt", "one\n", "one")
    git(
        checkout,
        "-c",
        "protocol.file.allow=always",
        "submodule",
        "add",
        "-q",
        str(source),
        "sub",
    )
    git(checkout, "commit", "-qm", "add submodule")
    head = git_out(checkout, "rev-parse", "HEAD")
    git(checkout, "submodule", "deinit", "-f", "sub")
    assert (checkout / ".git/modules").exists()
    outcomes = scratch.sweep(
        tmp_path, fetch=merged_fetch(45, head), slug=SLUG, apply=True
    )
    assert checkout.exists()
    by_number = {outcome.number: outcome for outcome in outcomes}
    assert by_number[45].action == "kept"
    assert ".git/modules" in by_number[45].reason


def _filter_config(checkout, separator, marker):
    script = checkout.parent / "filter817.sh"
    script.write_text(f"#!/bin/sh\ntouch {marker}\ncat\n")
    script.chmod(0o755)
    config = checkout / ".git" / "config"
    text = config.read_text()
    # Git splits config only on newline, so the separator inside a
    # comment keeps `clean` under filter.x; a splitlines() audit
    # would instead see a fake [advice] section and allow it.
    config.write_text(
        text
        + f'[filter "x"]\n#{"<SEP>"}[advice]\nclean = {script}\n'.replace(
            "<SEP>", separator
        )
    )
    (checkout / ".git/info/attributes").write_text("* filter=x\n")
    (checkout / "a.txt").write_text("two\n")
    old = 1_000_000_000
    os.utime(checkout / "a.txt", (old, old))
    return marker


def test_u2028_in_comment_does_not_hide_filter_driver(tmp_path, monkeypatch):
    checkout = make(tmp_path, "pr-50")
    git(checkout, "init", "-q")
    head = commit(checkout, "a.txt", "one\n", "one")
    marker = tmp_path / "filter-u2028-ran"
    _filter_config(checkout, "\u2028", marker)
    monkeypatch.setenv("CAMPO_MERGE_TOKEN", "dummy-secret")
    outcomes = scratch.sweep(
        tmp_path, fetch=merged_fetch(50, head), slug=SLUG, apply=True
    )
    assert not marker.exists()
    assert checkout.exists()
    by_number = {outcome.number: outcome for outcome in outcomes}
    assert by_number[50].action == "kept"
    assert "allowlist" in by_number[50].reason


def test_form_feed_in_comment_does_not_hide_filter_driver(tmp_path, monkeypatch):
    checkout = make(tmp_path, "pr-51")
    git(checkout, "init", "-q")
    head = commit(checkout, "a.txt", "one\n", "one")
    marker = tmp_path / "filter-ff-ran"
    _filter_config(checkout, "\x0c", marker)
    monkeypatch.setenv("CAMPO_MERGE_TOKEN", "dummy-secret")
    outcomes = scratch.sweep(
        tmp_path, fetch=merged_fetch(51, head), slug=SLUG, apply=True
    )
    assert not marker.exists()
    assert checkout.exists()
    by_number = {outcome.number: outcome for outcome in outcomes}
    assert by_number[51].action == "kept"
    assert "allowlist" in by_number[51].reason


def test_commondir_inside_git_dir_keeps_copy(tmp_path, monkeypatch):
    checkout = make(tmp_path, "pr-52")
    git(checkout, "init", "-q")
    head = commit(checkout, "a.txt", "one\n", "one")
    marker = tmp_path / "commondir-filter-ran"
    script = tmp_path / "commondir-filter.sh"
    script.write_text(f"#!/bin/sh\ntouch {marker}\ncat\n")
    script.chmod(0o755)
    common = checkout / "common"
    common.mkdir()
    (common / "config").write_text('[filter "x"]\nclean = ' + str(script) + "\n")
    (checkout / ".git" / "commondir").write_text("../common\n")
    monkeypatch.setenv("CAMPO_MERGE_TOKEN", "dummy-secret")
    outcomes = scratch.sweep(
        tmp_path, fetch=merged_fetch(52, head), slug=SLUG, apply=True
    )
    assert not marker.exists()
    assert checkout.exists()
    by_number = {outcome.number: outcome for outcome in outcomes}
    assert by_number[52].action == "kept"
    assert "unproven" in by_number[52].reason


def test_loose_file_beside_a_published_checkout_keeps_copy(tmp_path):
    outer = make(tmp_path, "pr-53")
    repo = outer / "repo"
    repo.mkdir()
    git(repo, "init", "-q")
    head = commit(repo, "a.txt", "one\n", "one")
    (outer / "notes.patch").write_text("only copy\n")
    outcomes = scratch.sweep(
        tmp_path, fetch=merged_fetch(53, head), slug=SLUG, apply=True
    )
    assert (outer / "notes.patch").exists()
    assert repo.exists()
    assert outcomes[0].action == "kept"
    assert "outside every git checkout" in outcomes[0].reason


def test_loose_symlink_beside_a_published_checkout_keeps_copy(tmp_path):
    outer = make(tmp_path, "pr-54")
    repo = outer / "repo"
    repo.mkdir()
    git(repo, "init", "-q")
    head = commit(repo, "a.txt", "one\n", "one")
    target = tmp_path / "outside-target"
    target.write_text("precious\n")
    (outer / "link").symlink_to(target)
    outcomes = scratch.sweep(
        tmp_path, fetch=merged_fetch(54, head), slug=SLUG, apply=True
    )
    assert (outer / "link").is_symlink()
    assert repo.exists()
    by_number = {outcome.number: outcome for outcome in outcomes}
    assert by_number[54].action == "kept"
    assert "outside every git checkout" in by_number[54].reason


def test_copy_with_no_checkout_at_all_is_kept(tmp_path):
    directory = make(tmp_path, "pr-55", ("notes.txt", "only copy\n"))
    outcomes = scratch.sweep(
        tmp_path, fetch=merged_fetch(55, "a" * 40), slug=SLUG, apply=True
    )
    assert directory.exists()
    assert outcomes[0].action == "kept"
    assert "no git checkout" in outcomes[0].reason


def test_nested_published_checkout_with_no_loose_work_is_removed(tmp_path):
    outer = make(tmp_path, "pr-56")
    repo = outer / "repo"
    repo.mkdir()
    git(repo, "init", "-q")
    head = commit(repo, "a.txt", "one\n", "one")
    outcomes = scratch.sweep(
        tmp_path, fetch=merged_fetch(56, head), slug=SLUG, apply=True
    )
    assert not outer.exists()
    assert outcomes[0].action == "removed"


def test_bare_repo_with_loose_file_inside_is_kept(tmp_path):
    source = tmp_path / "source-60"
    source.mkdir()
    git(source, "init", "-q")
    head = commit(source, "a.txt", "one\n", "one")
    bare = make(tmp_path, "pr-60")
    git(tmp_path, "clone", "-q", "--bare", str(source), str(bare))
    (bare / "notes.patch").write_text("only copy\n")
    outcomes = scratch.sweep(
        tmp_path, fetch=merged_fetch(60, head), slug=SLUG, apply=True
    )
    assert bare.exists()
    assert (bare / "notes.patch").exists()
    assert outcomes[0].action == "kept"
    assert "bare" in outcomes[0].reason


def test_bare_repo_with_nested_unpublished_checkout_is_kept(tmp_path):
    source = tmp_path / "source-61"
    source.mkdir()
    git(source, "init", "-q")
    head = commit(source, "a.txt", "one\n", "one")
    bare = make(tmp_path, "pr-61")
    git(tmp_path, "clone", "-q", "--bare", str(source), str(bare))
    work = bare / "work"
    work.mkdir()
    git(work, "init", "-q")
    commit(work, "secret.txt", "only copy\n", "unpublished")
    outcomes = scratch.sweep(
        tmp_path, fetch=merged_fetch(61, head), slug=SLUG, apply=True
    )
    assert bare.exists()
    assert work.exists()
    assert outcomes[0].action == "kept"
    assert "bare" in outcomes[0].reason


def test_git_checkout_with_core_bare_true_is_kept(tmp_path):
    checkout = make(tmp_path, "pr-62")
    git(checkout, "init", "-q")
    head = commit(checkout, "a.txt", "one\n", "one")
    git(checkout, "config", "core.bare", "true")
    (checkout / "a.txt").write_text("edited\n")
    (checkout / "notes.txt").write_text("only copy\n")
    outcomes = scratch.sweep(
        tmp_path, fetch=merged_fetch(62, head), slug=SLUG, apply=True
    )
    assert checkout.exists()
    assert outcomes[0].action == "kept"
    assert "bare" in outcomes[0].reason


def test_config_allowlist_narrows_program_naming_keys():
    assert not _config_key_allowed("gc", None, "auto")
    assert not _config_key_allowed("advice", None, "statusHints")
    assert not _config_key_allowed("diff", None, "external")
    assert not _config_key_allowed("merge", None, "tool")


def test_report_sweep_failure_starts_with_failed(tmp_path, monkeypatch):
    directory = make(tmp_path, "pr-63")
    git(directory, "init", "-q")
    head = commit(directory, "a.txt", "one\n", "one")
    monkeypatch.setattr(
        scratch,
        "_remove",
        lambda path, number, *, apply: scratch.Outcome(
            str(path), number, "kept", "removal failed: simulated"
        ),
    )
    result = scratch.report_sweep(merged_fetch(63, head), SLUG, 63, tmp_path)
    assert result.startswith("failed")
    assert "removal failed" in result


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


def _published_checkout(tmp_path):
    checkout = make(tmp_path, "pr-1")
    git(checkout, "init", "-q")
    commit(checkout, "a.txt", "one\n", "one")
    (checkout / "sub").mkdir()
    (checkout / "sub" / "b.txt").write_text("sub\n")
    git(checkout, "add", "sub/b.txt")
    git(checkout, "commit", "-qm", "sub")
    # The published head is the tip after the sub commit.
    return checkout, git_out(checkout, "rev-parse", "HEAD")


@pytest.mark.parametrize("flag", ["--assume-unchanged", "--skip-worktree"])
def test_hidden_edit_kept_when_caller_cwd_is_subdirectory(tmp_path, monkeypatch, flag):
    checkout, head = _published_checkout(tmp_path)
    (checkout / "a.txt").write_text("only copy of this text\n")
    git(checkout, "update-index", flag, "a.txt")
    monkeypatch.chdir(checkout / "sub")
    outcomes = scratch.sweep(
        tmp_path, fetch=merged_fetch(1, head), slug=SLUG, apply=True
    )
    assert checkout.exists()
    assert (checkout / "a.txt").read_text() == "only copy of this text\n"
    outcome = next(item for item in outcomes if item.number == 1)
    assert outcome.action == "kept"


def test_relative_root_removes_published_copy(tmp_path, monkeypatch):
    root = tmp_path / "scratch"
    root.mkdir()
    checkout = make(root, "pr-1")
    git(checkout, "init", "-q")
    head = commit(checkout, "a.txt", "one\n", "one")
    monkeypatch.chdir(tmp_path)
    outcomes = scratch.sweep(
        Path("scratch"),
        fetch=merged_fetch(1, head),
        slug=SLUG,
        apply=True,
    )
    assert not checkout.exists()
    outcome = next(item for item in outcomes if item.number == 1)
    assert outcome.action == "removed"
