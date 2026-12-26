"""Review 829: git runs in the audited checkout; relative roots work."""

from pathlib import Path

import pytest

from control_plane.delivery import scratch
from tests.test_delivery_scratch import SLUG, commit, git, git_out, make, merged_fetch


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
