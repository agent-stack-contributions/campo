"""Review 819: bare repositories and core.bare=true checkouts."""

from control_plane.delivery import scratch
from control_plane.delivery.scratch_config import _config_key_allowed
from tests.test_delivery_scratch import SLUG, commit, git, make, merged_fetch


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
