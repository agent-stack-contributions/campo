"""Review 824: Unicode-whitespace branch names must not slip past _check_refs."""

import pytest

from control_plane.delivery import scratch
from tests.test_delivery_scratch import SLUG, commit, git, make, merged_fetch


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
