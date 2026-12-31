"""Scratch copies go only when their pull request merges, and only when idle."""

import json
import shutil
import subprocess

import pytest

from control_plane.delivery import scratch
from control_plane.delivery.scratch import Outcome

SLUG = "campo-team/campo"


def fake_fetch(rows, calls=None):
    def fetch(path):
        if calls is not None:
            calls.append(path)
        number = int(path.rsplit("/", 1)[1])
        value = rows[number]
        if isinstance(value, Exception):
            raise value
        return value

    return fetch


def make(root, name, *files):
    directory = root / name
    directory.mkdir(parents=True)
    for relative, text in files:
        target = directory / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)
    return directory


def git(directory, *args):
    binary = shutil.which("git")
    assert binary is not None
    subprocess.run(  # noqa: S603 -- fixed git fixture command
        [binary, *args], cwd=directory, check=True, capture_output=True
    )


def git_out(directory, *args):
    binary = shutil.which("git")
    assert binary is not None
    done = subprocess.run(  # noqa: S603 -- fixed git fixture command
        [binary, *args], cwd=directory, check=True, capture_output=True, text=True
    )
    return done.stdout.strip()


def commit(directory, filename, text, message):
    git(directory, "config", "user.name", "Test")
    git(directory, "config", "user.email", "test@example.com")
    (directory / filename).write_text(text)
    git(directory, "add", filename)
    git(directory, "commit", "-qm", message)
    return git_out(directory, "rev-parse", "HEAD")


def merged_fetch(number, head_sha):
    return fake_fetch(
        {number: {"state": "closed", "merged": True, "head": {"sha": head_sha}}}
    )


def test_pull_number_only_accepts_pr_names():
    assert scratch.pull_number("pr-42") == 42
    assert scratch.pull_number("pr-42-review") == 42
    assert scratch.pull_number("pr-0") is None
    assert scratch.pull_number("pr-") is None
    assert scratch.pull_number("pr-x") is None
    assert scratch.pull_number("campo-cam950") is None
    assert scratch.pull_number("pr-42/extra") is None


def test_merged_copy_is_removed_and_everything_else_kept(tmp_path):
    merged = make(tmp_path, "pr-1")
    git(merged, "init", "-q")  # empty checkout: no loose work, HEAD unborn
    open_pr = make(tmp_path, "pr-2", (".keep", ""))
    closed_unmerged = make(tmp_path, "pr-3", (".keep", ""))
    untied = make(tmp_path, "notes", (".keep", ""))
    fetch = fake_fetch(
        {
            1: {"state": "closed", "merged": True},
            2: {"state": "open", "merged": False},
            3: {"state": "closed", "merged": False},
        }
    )
    outcomes = scratch.sweep(tmp_path, fetch=fetch, slug=SLUG, apply=True)

    assert not merged.exists()
    assert open_pr.exists()
    assert closed_unmerged.exists()
    assert untied.exists()
    by_number = {outcome.number: outcome for outcome in outcomes if outcome.number}
    assert by_number[1].action == "removed"
    assert by_number[2].action == "kept"
    assert "not merged" in by_number[2].reason
    assert by_number[3].action == "kept"
    assert "not merged" in by_number[3].reason
    assert any(
        outcome.number is None and "not tied" in outcome.reason for outcome in outcomes
    )


def test_dry_run_reports_without_deleting(tmp_path):
    directory = make(tmp_path, "pr-9-review")
    git(directory, "init", "-q")
    outcomes = scratch.sweep(
        tmp_path,
        fetch=fake_fetch({9: {"state": "closed", "merged": True}}),
        slug=SLUG,
    )
    assert directory.exists()
    assert outcomes == [
        Outcome(str(directory), 9, "would-remove", "pull request #9 is merged")
    ]


def test_lookup_failure_keeps_the_copy(tmp_path):
    directory = make(tmp_path, "pr-4", (".keep", ""))
    outcomes = scratch.sweep(
        tmp_path, fetch=fake_fetch({4: RuntimeError("boom")}), slug=SLUG, apply=True
    )
    assert directory.exists()
    assert outcomes[0].action == "kept"
    assert "could not verify" in outcomes[0].reason


def test_in_use_marker_keeps_even_a_merged_copy(tmp_path):
    directory = make(tmp_path, "pr-5", (".campo-in-use", ""))
    calls: list[str] = []
    outcomes = scratch.sweep(
        tmp_path,
        fetch=fake_fetch({5: {"state": "closed", "merged": True}}, calls),
        slug=SLUG,
        apply=True,
    )
    assert directory.exists()
    assert outcomes[0].action == "kept"
    assert "in use" in outcomes[0].reason
    assert calls == []  # in use is decided before any lookup


def test_dirty_git_checkout_is_kept_and_clean_one_removed(tmp_path):
    dirty = make(tmp_path, "pr-6")
    git(dirty, "init", "-q")
    (dirty / "change.txt").write_text("uncommitted\n")
    clean = make(tmp_path, "pr-7")
    git(clean, "init", "-q")
    outcomes = scratch.sweep(
        tmp_path,
        fetch=fake_fetch(
            {
                6: {"state": "closed", "merged": True},
                7: {"state": "closed", "merged": True},
            }
        ),
        slug=SLUG,
        apply=True,
    )
    assert dirty.exists()
    assert not clean.exists()
    by_number = {outcome.number: outcome for outcome in outcomes}
    assert by_number[6].action == "kept"
    assert "uncommitted" in by_number[6].reason
    assert by_number[7].action == "removed"


def test_numbers_filter_skips_other_pull_requests(tmp_path):
    first = make(tmp_path, "pr-8", (".keep", ""))
    second = make(tmp_path, "pr-9")
    git(second, "init", "-q")
    calls: list[str] = []
    scratch.sweep(
        tmp_path,
        fetch=fake_fetch({9: {"state": "closed", "merged": True}}, calls),
        slug=SLUG,
        numbers={9},
        apply=True,
    )
    assert first.exists()
    assert not second.exists()
    assert calls == [f"/repos/{SLUG}/pulls/9"]


def test_symlink_is_never_followed_or_removed(tmp_path):
    target = make(tmp_path, "real-target", (".keep", ""))
    (tmp_path / "pr-10").symlink_to(target, target_is_directory=True)
    outcomes = scratch.sweep(tmp_path, fetch=fake_fetch({}), slug=SLUG, apply=True)
    assert target.exists()
    assert all(outcome.action == "kept" for outcome in outcomes)


def test_missing_root_is_an_error(tmp_path):
    with pytest.raises(ValueError, match="not a directory"):
        scratch.sweep(tmp_path / "absent", fetch=fake_fetch({}), slug=SLUG)


def test_cli_is_dry_run_unless_applied(tmp_path, monkeypatch, capsys):
    directory = make(tmp_path, "pr-11")
    git(directory, "init", "-q")

    class FakeClient:
        def __init__(self, origin, token):
            assert token == "secret-token"  # noqa: S105 -- test double value

        def call(self, path):
            assert path == f"/repos/{SLUG}/pulls/11"
            return {"state": "closed", "merged": True}

    monkeypatch.setattr(scratch, "ForgejoClient", FakeClient)
    monkeypatch.setenv("CAMPO_TEST_TOKEN", "secret-token")
    args = [
        "--root",
        str(tmp_path),
        "--repository",
        SLUG,
        "--git-url",
        "http://forgejo:3000",
        "--token-env",
        "CAMPO_TEST_TOKEN",
    ]
    assert scratch.main(args) == 0
    assert directory.exists()
    assert json.loads(capsys.readouterr().out)[0]["action"] == "would-remove"

    assert scratch.main([*args, "--apply"]) == 0
    assert not directory.exists()
    assert json.loads(capsys.readouterr().out)[0]["action"] == "removed"


def test_merge_run_removes_only_the_merged_pull_requests_copy(tmp_path, monkeypatch):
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
    (tmp_path / "pr-8").mkdir()
    forge = Forge([pull()], [approval()], GREEN, SAFE)
    forge.main_statuses = GREEN
    original_call = forge.call

    def call_after_merge(path, body=None, method=None):
        if forge.merged and path.endswith("/pulls/7"):
            return {**pull(), "state": "closed", "merged": True}
        return original_call(path, body, method)

    monkeypatch.setattr(forge, "call", call_after_merge)
    from control_plane.delivery import merge

    result = merge.run(forge, Board(), CONF, NOW, scratch_root=tmp_path)
    assert result[f"PR-7@{HEAD}"] == f"merged at {HEAD}"
    assert result[f"PR-7@{HEAD}:scratch"] == "removed 1 scratch copy/copies"
    assert not (tmp_path / "pr-7").exists()
    assert (tmp_path / "pr-8").exists()


def test_unpushed_commit_is_kept_but_published_head_is_removed(tmp_path):
    unpublished = make(tmp_path, "pr-20")
    git(unpublished, "init", "-q")
    base = commit(unpublished, "a.txt", "one\n", "one")
    tip = commit(unpublished, "b.txt", "two\n", "two")
    published = make(tmp_path, "pr-21")
    git(published, "init", "-q")
    head = commit(published, "a.txt", "one\n", "one")
    outcomes = scratch.sweep(
        tmp_path,
        fetch=fake_fetch(
            {
                20: {
                    "state": "closed",
                    "merged": True,
                    "head": {"sha": base},  # only the ancestor is published
                },
                21: {
                    "state": "closed",
                    "merged": True,
                    "head": {"sha": head},
                },
            }
        ),
        slug=SLUG,
        apply=True,
    )
    assert unpublished.exists()  # clean, but its only commit was never published
    assert not published.exists()
    by_number = {outcome.number: outcome for outcome in outcomes}
    assert by_number[20].action == "kept"
    assert "not published" in by_number[20].reason
    assert by_number[21].action == "removed"
    assert tip != base


def test_branch_published_only_via_a_remote_ref_is_removed(tmp_path):
    remote = tmp_path / "origin.git"
    git(tmp_path, "init", "-q", "--bare", str(remote))
    checkout = make(tmp_path, "pr-22")
    git(checkout, "init", "-q")
    commit(checkout, "a.txt", "one\n", "one")
    git(checkout, "remote", "add", "origin", str(remote))
    git(checkout, "push", "-q", "origin", "HEAD:main")
    git(checkout, "fetch", "-q", "origin")
    outcomes = scratch.sweep(
        tmp_path,
        fetch=merged_fetch(22, "0" * 40),  # head sha alone does not publish it
        slug=SLUG,
        apply=True,
    )
    assert not checkout.exists()
    by_number = {outcome.number: outcome for outcome in outcomes}
    assert by_number[22].action == "removed"


def test_unpublished_branch_other_than_head_is_kept(tmp_path):
    checkout = make(tmp_path, "pr-23")
    git(checkout, "init", "-q")
    head = commit(checkout, "a.txt", "one\n", "one")
    initial_branch = git_out(checkout, "branch", "--show-current")
    git(checkout, "checkout", "-qb", "side")
    commit(checkout, "b.txt", "side\n", "side")
    git(checkout, "checkout", "-q", initial_branch)
    outcomes = scratch.sweep(
        tmp_path, fetch=merged_fetch(23, head), slug=SLUG, apply=True
    )
    assert checkout.exists()
    assert outcomes[0].action == "kept"
    assert "not published" in outcomes[0].reason


def test_detached_head_is_checked(tmp_path):
    unpushed = make(tmp_path, "pr-24")
    git(unpushed, "init", "-q")
    first = commit(unpushed, "a.txt", "one\n", "one")
    commit(unpushed, "b.txt", "two\n", "two")
    git(unpushed, "checkout", "-q", "--detach", "HEAD")
    published = make(tmp_path, "pr-25")
    git(published, "init", "-q")
    head = commit(published, "a.txt", "one\n", "one")
    git(published, "checkout", "-q", "--detach", "HEAD")
    outcomes = scratch.sweep(
        tmp_path,
        fetch=fake_fetch(
            {
                24: {"state": "closed", "merged": True, "head": {"sha": first}},
                25: {"state": "closed", "merged": True, "head": {"sha": head}},
            }
        ),
        slug=SLUG,
        apply=True,
    )
    assert unpushed.exists()
    assert not published.exists()
    by_number = {outcome.number: outcome for outcome in outcomes}
    assert by_number[24].action == "kept"
    assert "not published" in by_number[24].reason


def test_stash_is_kept_even_when_every_branch_is_published(tmp_path):
    checkout = make(tmp_path, "pr-26")
    git(checkout, "init", "-q")
    head = commit(checkout, "a.txt", "one\n", "one")
    (checkout / "a.txt").write_text("work in progress\n")
    git(checkout, "stash", "-qm", "wip")
    assert git_out(checkout, "status", "--porcelain") == ""
    outcomes = scratch.sweep(
        tmp_path, fetch=merged_fetch(26, head), slug=SLUG, apply=True
    )
    assert checkout.exists()
    assert outcomes[0].action == "kept"
    assert "stash" in outcomes[0].reason


def test_nested_checkout_with_unpushed_commit_is_kept(tmp_path):
    outer = make(tmp_path, "pr-27")
    nested = outer / "inner"
    nested.mkdir()
    git(nested, "init", "-q")
    base = commit(nested, "a.txt", "one\n", "one")
    commit(nested, "b.txt", "two\n", "two")
    outcomes = scratch.sweep(
        tmp_path, fetch=merged_fetch(27, base), slug=SLUG, apply=True
    )
    assert outer.exists()
    assert nested.exists()
    assert outcomes[0].action == "kept"
    assert "not published" in outcomes[0].reason


def test_nested_checkout_fully_published_is_removed_with_its_parent(tmp_path):
    outer = make(tmp_path, "pr-28")
    nested = outer / "inner"
    nested.mkdir()
    git(nested, "init", "-q")
    head = commit(nested, "a.txt", "one\n", "one")
    outcomes = scratch.sweep(
        tmp_path, fetch=merged_fetch(28, head), slug=SLUG, apply=True
    )
    assert not outer.exists()
    assert outcomes[0].action == "removed"
