"""Review 831: ignorecase hiding, alternates borrowers, info/grafts."""

import shutil
import subprocess

import pytest

from control_plane.delivery import scratch
from tests.test_delivery_scratch import SLUG, commit, git, git_out, make, merged_fetch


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
