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


def test_pull_number_only_accepts_pr_names():
    assert scratch.pull_number("pr-42") == 42
    assert scratch.pull_number("pr-42-review") == 42
    assert scratch.pull_number("pr-0") is None
    assert scratch.pull_number("pr-") is None
    assert scratch.pull_number("pr-x") is None
    assert scratch.pull_number("campo-cam950") is None
    assert scratch.pull_number("pr-42/extra") is None


def test_merged_copy_is_removed_and_everything_else_kept(tmp_path):
    merged = make(tmp_path, "pr-1", (".keep", ""))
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
    directory = make(tmp_path, "pr-9-review", (".keep", ""))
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
    calls = []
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
    second = make(tmp_path, "pr-9", (".keep", ""))
    calls = []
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
    directory = make(tmp_path, "pr-11", (".keep", ""))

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
