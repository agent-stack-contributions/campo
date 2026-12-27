"""Review 817: git's own config parser, commondir, loose work."""

import os

from control_plane.delivery import scratch
from tests.test_delivery_scratch import SLUG, commit, git, make, merged_fetch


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
