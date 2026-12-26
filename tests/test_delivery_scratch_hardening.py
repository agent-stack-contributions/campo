"""Review 810 hardening: untrusted copies, local refs, bare/linked repos."""

from control_plane.delivery import scratch
from control_plane.delivery.scratch import Outcome
from tests.test_delivery_scratch import (
    SLUG,
    commit,
    fake_fetch,
    git,
    git_out,
    make,
    merged_fetch,
)


def test_repo_fsmonitor_hook_never_runs_and_inherited_git_env_is_ignored(
    tmp_path, monkeypatch
):
    checkout = make(tmp_path, "pr-30")
    git(checkout, "init", "-q")
    head = commit(checkout, "a.txt", "one\n", "one")
    marker = tmp_path / "fsmonitor-ran"
    hook = tmp_path / "fsmonitor.sh"
    hook.write_text(f"#!/bin/sh\ntouch {marker}\n")
    hook.chmod(0o755)
    git(checkout, "config", "core.fsmonitor", str(hook))
    monkeypatch.setenv("CAMPO_MERGE_TOKEN", "dummy-secret")
    monkeypatch.setenv("GIT_DIR", str(tmp_path / "bogus"))
    monkeypatch.setenv("GIT_WORK_TREE", str(tmp_path / "bogus"))
    outcomes = scratch.sweep(
        tmp_path, fetch=merged_fetch(30, head), slug=SLUG, apply=True
    )
    assert not marker.exists()  # repo-controlled fsmonitor must not run
    assert checkout.exists()  # config outside allowlist: keep, do not run git
    by_number = {outcome.number: outcome for outcome in outcomes}
    assert by_number[30].action == "kept"
    assert "allowlist" in by_number[30].reason


def test_commit_reachable_only_from_a_local_tag_is_kept(tmp_path):
    unpublished = make(tmp_path, "pr-31")
    git(unpublished, "init", "-q")
    base = commit(unpublished, "a.txt", "one\n", "one")
    commit(unpublished, "b.txt", "two\n", "two")
    git(unpublished, "tag", "v1")
    git(unpublished, "checkout", "-q", base)
    published = make(tmp_path, "pr-32")
    git(published, "init", "-q")
    head = commit(published, "a.txt", "one\n", "one")
    git(published, "tag", "v1")
    outcomes = scratch.sweep(
        tmp_path,
        fetch=fake_fetch(
            {
                31: {"state": "closed", "merged": True, "head": {"sha": base}},
                32: {"state": "closed", "merged": True, "head": {"sha": head}},
            }
        ),
        slug=SLUG,
        apply=True,
    )
    assert unpublished.exists()  # tag-only commit is unpublished work
    assert not published.exists()
    by_number = {outcome.number: outcome for outcome in outcomes}
    assert by_number[31].action == "kept"
    assert "not published" in by_number[31].reason
    assert by_number[32].action == "removed"


def test_untracked_file_hidden_by_showuntrackedfiles_no_is_kept(tmp_path):
    checkout = make(tmp_path, "pr-33")
    git(checkout, "init", "-q")
    head = commit(checkout, "a.txt", "one\n", "one")
    git(checkout, "config", "status.showUntrackedFiles", "no")
    (checkout / "new.txt").write_text("untracked\n")
    outcomes = scratch.sweep(
        tmp_path, fetch=merged_fetch(33, head), slug=SLUG, apply=True
    )
    assert checkout.exists()
    assert outcomes[0].action == "kept"
    assert "uncommitted" in outcomes[0].reason


def test_nested_bare_repo_with_unpushed_branch_is_kept(tmp_path):
    outer = make(tmp_path, "pr-34")
    source = tmp_path / "source-34"
    source.mkdir()
    git(source, "init", "-q")
    base = commit(source, "a.txt", "one\n", "one")
    tip = commit(source, "b.txt", "two\n", "two")
    bare = outer / "nested.git"
    git(outer, "init", "-q", "--bare", str(bare))
    git(source, "push", "-q", str(bare), "HEAD:main")
    published_outer = make(tmp_path, "pr-35")
    published_bare = published_outer / "nested.git"
    git(published_outer, "init", "-q", "--bare", str(published_bare))
    git(source, "push", "-q", str(published_bare), "HEAD:main")
    outcomes = scratch.sweep(
        tmp_path,
        fetch=fake_fetch(
            {
                34: {"state": "closed", "merged": True, "head": {"sha": base}},
                35: {"state": "closed", "merged": True, "head": {"sha": tip}},
            }
        ),
        slug=SLUG,
        apply=True,
    )
    # Review 819: any bare repo is kept, even a fully published one --
    # loose files or nested checkouts inside it cannot be proven safe.
    assert outer.exists()
    assert bare.exists()
    assert published_outer.exists()
    by_number = {outcome.number: outcome for outcome in outcomes}
    assert by_number[34].action == "kept"
    assert "bare" in by_number[34].reason
    assert by_number[35].action == "kept"
    assert "bare" in by_number[35].reason


def test_linked_worktree_outside_the_copy_is_kept(tmp_path):
    checkout = make(tmp_path, "pr-36")
    git(checkout, "init", "-q")
    head = commit(checkout, "a.txt", "one\n", "one")
    external = tmp_path / "external-worktree"
    git(checkout, "worktree", "add", "-q", str(external), "-b", "linked", "HEAD")
    outcomes = scratch.sweep(
        tmp_path, fetch=merged_fetch(36, head), slug=SLUG, apply=True
    )
    assert checkout.exists()
    assert external.exists()
    assert git_out(external, "rev-parse", "HEAD") == head  # still usable
    by_number = {outcome.number: outcome for outcome in outcomes}
    assert by_number[36].action == "kept"
    assert "linked worktrees" in by_number[36].reason


def test_unreadable_subdirectory_fails_closed_before_deleting(tmp_path):
    checkout = make(tmp_path, "pr-37")
    git(checkout, "init", "-q")
    head = commit(checkout, "a.txt", "one\n", "one")
    hidden = checkout / "hidden"
    hidden.mkdir()
    (hidden / ".keep").write_text("")
    hidden.chmod(0o000)
    try:
        outcomes = scratch.sweep(
            tmp_path, fetch=merged_fetch(37, head), slug=SLUG, apply=True
        )
    finally:
        hidden.chmod(0o755)
    assert checkout.exists()
    assert outcomes[0].action == "kept"
    assert "traverse" in outcomes[0].reason


def test_merge_run_surfaces_a_removal_failure(tmp_path, monkeypatch):
    from tests.test_autonomous_merge import (
        CONF,
        GREEN,
        HEAD,
        NOW,
        SAFE,
        Board,
        Forge,
        approval,
        pull,
    )

    (tmp_path / "pr-7").mkdir()
    git(tmp_path / "pr-7", "init", "-q")
    forge = Forge([pull()], [approval()], GREEN, SAFE)
    forge.main_statuses = GREEN
    original_call = forge.call

    def call_after_merge(path, body=None, method=None):
        if forge.merged and path.endswith("/pulls/7"):
            return {**pull(), "state": "closed", "merged": True}
        return original_call(path, body, method)

    monkeypatch.setattr(forge, "call", call_after_merge)
    monkeypatch.setattr(
        scratch,
        "_remove",
        lambda path, number, *, apply: Outcome(
            str(path), number, "kept", "removal failed: simulated"
        ),
    )
    from control_plane.delivery import merge

    result = merge.run(forge, Board(), CONF, NOW, scratch_root=tmp_path)
    assert (tmp_path / "pr-7").exists()
    assert "removal failed" in result[f"PR-7@{HEAD}:scratch"]
    assert result[f"PR-7@{HEAD}:scratch"] != "no scratch copy removed"
