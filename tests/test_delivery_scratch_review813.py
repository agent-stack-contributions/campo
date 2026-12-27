"""Review 813: config audit, hidden/ignored files, submodules."""

from control_plane.delivery import scratch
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
