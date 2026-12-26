"""Fetching the sandbox's `main` stores Git data and leaves the host checkout alone."""

import io
import json
import shutil
import stat
from types import SimpleNamespace

import pytest

from control_plane.sandbox import cli, forge, update_fetch
from control_plane.sandbox.handoff import git

REF = "refs/campo/update/campo-fixture"


def commit(checkout, text):
    (checkout / "README").write_text(text)
    git(checkout, "add", "README")
    git(checkout, "commit", "-m", text)
    return git(checkout, "rev-parse", "HEAD")


def snapshot(checkout):
    """Every working file, the index, HEAD, branches, configuration and hooks."""
    kept = {}
    for path in sorted(checkout.rglob("*")):
        relative = path.relative_to(checkout).as_posix()
        if relative.startswith((".git/objects", ".git/refs/campo")):
            continue
        content = path.read_bytes() if path.is_file() else None
        kept[relative] = (stat.S_IMODE(path.lstat().st_mode), content)
    return kept


@pytest.fixture
def lab(tmp_path, monkeypatch, capsys):
    """A sandbox whose transfer runs the real guest command on a local repository."""
    forgejo = tmp_path / "forgejo"
    forgejo.mkdir()
    git(forgejo, "init", "--initial-branch=main")
    git(forgejo, "config", "user.name", "Local fixture")
    git(forgejo, "config", "user.email", "local@example.test")
    base = commit(forgejo, "Imported")
    applied = commit(forgejo, "Applied")
    host = tmp_path / "host"
    shutil.copytree(forgejo, host)
    merged = commit(forgejo, "Merged")

    sandbox = cli.Sandbox("limactl", tmp_path, "campo-fixture")
    sandbox.state.write_text(json.dumps({"instance_id": "a" * 32, "revision": applied}))
    sandbox.repository_state.mkdir()
    record = sandbox.repository_state / "app.json"
    record.write_text(json.dumps({"base": base, "operation": "fixture", "ready": True}))

    repository = SimpleNamespace(
        alias="app",
        origin=str(forgejo),
        headers="",
        require_owned=lambda: {},
        require_actions_policy=lambda: None,
        protect=lambda: None,
    )
    monkeypatch.setattr(forge, "PRIVATE", tmp_path)
    monkeypatch.setattr(forge, "local_forge", lambda _port: None)
    monkeypatch.setattr(forge, "admission", lambda *_args, **_kwargs: repository)

    def transfer(action, alias, revision, *extra, download=None):
        bundle = str(download or "unused.bundle")
        monkeypatch.setattr(
            "sys.argv", ["forge", action, "3000", alias, revision, bundle]
        )
        monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(extra)))
        forge.main()
        return capsys.readouterr().out

    monkeypatch.setattr(sandbox, "repo", transfer)
    return SimpleNamespace(
        sandbox=sandbox,
        forgejo=forgejo,
        host=host,
        base=base,
        applied=applied,
        merged=merged,
        record=record,
    )


def refuse(lab, match, error=RuntimeError):
    before = snapshot(lab.host)
    with pytest.raises(error, match=match):
        update_fetch.fetch_main(lab.sandbox, "app", lab.host)
    assert snapshot(lab.host) == before
    assert git(lab.host, "for-each-ref", "refs/campo") == ""


def test_main_is_stored_and_the_host_checkout_is_untouched(lab, tmp_path):
    marker = tmp_path / "hook-ran"
    for hook in ("reference-transaction", "post-checkout", "post-merge"):
        script = lab.host / ".git/hooks" / hook
        script.parent.mkdir(exist_ok=True)
        script.write_text(f"#!/bin/sh\ntouch '{marker}'\n")
        script.chmod(0o755)
    (lab.host / "README").write_text("Uncommitted edit")
    (lab.host / "untracked").write_text("Local file")
    before = snapshot(lab.host)

    assert update_fetch.fetch_main(lab.sandbox, "app", lab.host) == lab.merged

    assert snapshot(lab.host) == before
    assert not marker.exists()
    assert git(lab.host, "rev-parse", REF) == lab.merged
    assert git(lab.host, "show", f"{lab.merged}:README") == "Merged"
    assert git(lab.host, "rev-parse", "main") == lab.applied


def test_a_later_fetch_moves_the_stored_commit(lab):
    update_fetch.fetch_main(lab.sandbox, "app", lab.host)
    newer = commit(lab.forgejo, "Merged later")
    assert update_fetch.fetch_main(lab.sandbox, "app", lab.host) == newer
    assert git(lab.host, "rev-parse", REF) == newer


def test_history_rewritten_before_the_applied_revision_is_refused(lab):
    git(lab.forgejo, "reset", "--hard", lab.base)
    commit(lab.forgejo, "Rewritten")
    refuse(lab, "doesn't contain the applied revision")


def test_history_rewritten_before_the_import_is_refused(lab):
    git(lab.forgejo, "checkout", "--orphan", "fresh")
    commit(lab.forgejo, "Unrelated")
    git(lab.forgejo, "branch", "-M", "fresh", "main")
    refuse(lab, "doesn't contain the imported base")


def test_a_host_commit_that_was_never_merged_is_refused(lab):
    commit(lab.host, "Only on the host")
    refuse(lab, "doesn't contain the host checkout")


def test_a_host_replacement_ref_cannot_fake_the_ancestry(lab):
    local = commit(lab.host, "Only on the host")
    git(lab.host, "fetch", str(lab.forgejo), "main")
    git(lab.host, "replace", "--graft", lab.merged, local)
    refuse(lab, "doesn't contain the host checkout")


def test_main_moving_during_the_export_is_refused(lab, monkeypatch):
    transfer = lab.sandbox.repo

    def moving(action, *args, **kwargs):
        if action == "export":
            commit(lab.forgejo, "Merged meanwhile")
        return transfer(action, *args, **kwargs)

    monkeypatch.setattr(lab.sandbox, "repo", moving)
    refuse(lab, "app:main moved")


def test_a_damaged_bundle_is_refused(lab, monkeypatch):
    transfer = lab.sandbox.repo

    def damaged(action, *args, **kwargs):
        result = transfer(action, *args, **kwargs)
        if action == "export":
            bundle = kwargs["download"]
            bundle.write_bytes(bundle.read_bytes()[:-30])
        return result

    monkeypatch.setattr(lab.sandbox, "repo", damaged)
    refuse(lab, "Git fetch failed")


def test_an_unfinished_import_is_refused(lab):
    record = json.loads(lab.record.read_text())
    lab.record.write_text(json.dumps({**record, "ready": False}))
    refuse(lab, "Finish importing app", ValueError)
