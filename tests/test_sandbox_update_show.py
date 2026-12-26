"""`campo sandbox update` shows merged work, refuses unread changes and applies nothing."""

import argparse
import json
import shutil
import stat
import subprocess
import time
from types import SimpleNamespace

import pytest

from control_plane.sandbox import cli, lifecycle, settings, update
from control_plane.sandbox.handoff import git

PROTECTED = "control_plane/sandbox/vm.py"
INSIDE = "docs/guide.md"


def commit(repository, message, files):
    for path, text in files.items():
        target = repository / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)
    git(repository, "add", "--all")
    git(repository, "commit", "-m", message)
    return git(repository, "rev-parse", "HEAD")


def snapshot(checkout):
    return {
        path.relative_to(checkout).as_posix(): (
            stat.S_IMODE(path.lstat().st_mode),
            path.read_bytes() if path.is_file() else None,
        )
        for path in checkout.rglob("*")
        if not path.relative_to(checkout).as_posix().startswith(".git/objects")
    }


@pytest.fixture
def lab(tmp_path, monkeypatch):
    """A host checkout, and a sandbox `main` that tests can move ahead of it."""
    forgejo = tmp_path / "forgejo"
    forgejo.mkdir()
    git(forgejo, "init", "--initial-branch=main")
    git(forgejo, "config", "user.name", "Local fixture")
    git(forgejo, "config", "user.email", "local@example.test")
    applied = commit(forgejo, "Applied", {PROTECTED: "old\n", INSIDE: "old\n"})
    host = tmp_path / "host"
    shutil.copytree(forgejo, host)

    sandbox = cli.Sandbox("limactl", tmp_path, "campo-fixture")
    sandbox.state.write_text(json.dumps({"instance_id": "a" * 32, "revision": applied}))
    sandbox.repository_state.mkdir()
    (sandbox.repository_state / "campo.json").write_text(
        json.dumps({"base": applied, "operation": "fixture", "ready": True})
    )
    fixture = SimpleNamespace(
        sandbox=sandbox, forgejo=forgejo, host=host, applied=applied, check="success"
    )

    # The transfer itself is covered by test_sandbox_update_fetch.py.
    def fetch(_lab, _alias, checkout):
        git(checkout, "fetch", "--no-write-fetch-head", str(forgejo), "main")
        return git(forgejo, "rev-parse", "main")

    def repo(action, _alias, revision, *_extra):
        assert action == "check"
        return json.dumps({"commit": revision, "check": fixture.check})

    def guest(*args, **_kwargs):
        if args[:2] == ("docker", "ps"):
            return b"server\n"
        assert args[:3] == ("docker", "exec", "server")
        return f"{time.time() - 90000}\n{time.time() - 7500}\n".encode()

    monkeypatch.setattr(update, "fetch_main", fetch)
    monkeypatch.setattr(sandbox, "repo", repo)
    monkeypatch.setattr(sandbox, "guest", guest)
    monkeypatch.setattr(
        lifecycle, "sandbox_settings", lambda _lab, _file: {"revision": applied}
    )
    monkeypatch.setattr(
        settings, "applied", lambda state: {"revision": state["revision"]}
    )
    return fixture


def show(lab):
    before, state = snapshot(lab.host), lab.sandbox.state.read_bytes()
    try:
        return update.show(lab.sandbox, "campo", lab.host / "work.yml", lab.host)
    finally:
        assert snapshot(lab.host) == before
        assert lab.sandbox.state.read_bytes() == state


def test_shows_everything_for_an_accepted_update(lab, capsys):
    new = commit(lab.forgejo, "Improve the guide", {INSIDE: "new\n"})

    assert show(lab) == new

    output = capsys.readouterr().out
    assert "Commits (1):" in output
    assert "Improve the guide" in output
    assert f"modified   {INSIDE} [inside-only]" in output
    assert "Check result: success" in output
    assert f'+  "revision": "{new}"' in output
    assert "2 h 5 min old" in output


def test_protected_file_that_differs_from_the_host_checkout_is_refused(lab, capsys):
    commit(lab.forgejo, "Both", {PROTECTED: "new\n", INSIDE: "new\n"})

    with pytest.raises(
        RuntimeError, match=f"differ from the host checkout.*{PROTECTED}"
    ):
        show(lab)

    output = capsys.readouterr().out
    assert output.index(PROTECTED) < output.index(INSIDE)
    assert "protected, differs from the host checkout" in output


def test_protected_file_identical_to_the_host_checkout_is_accepted(lab, capsys):
    commit(lab.forgejo, "Protected", {PROTECTED: "new\n"})
    git(lab.host, "pull", "--ff-only", str(lab.forgejo), "main")
    new = commit(lab.forgejo, "Inside", {INSIDE: "new\n"})

    assert show(lab) == new
    assert f"{PROTECTED} [protected]" in capsys.readouterr().out


def test_protected_change_reverted_since_the_checkout_is_refused(lab):
    # The commit equals the applied version here, but not what the owner has read.
    commit(lab.forgejo, "Protected", {PROTECTED: "new\n"})
    git(lab.host, "pull", "--ff-only", str(lab.forgejo), "main")
    commit(lab.forgejo, "Revert", {PROTECTED: "old\n", INSIDE: "new\n"})

    with pytest.raises(RuntimeError, match=PROTECTED):
        show(lab)


@pytest.mark.parametrize("path", [INSIDE, "untracked.py"])
def test_uncommitted_change_in_the_checkout_is_refused(lab, path):
    commit(lab.forgejo, "Inside", {INSIDE: "new\n"})
    (lab.host / path).write_text("local\n")

    with pytest.raises(RuntimeError, match=f"uncommitted changes.*{path}"):
        show(lab)


def test_file_hidden_with_export_ignore_still_appears(lab):
    commit(
        lab.forgejo,
        "Hide",
        {".gitattributes": "hidden.py export-ignore -diff\n", "hidden.py": "x\n"},
    )

    with pytest.raises(RuntimeError, match=r"\.gitattributes, hidden\.py"):
        show(lab)


def test_move_out_of_a_protected_folder_is_refused(lab):
    git(lab.forgejo, "mv", PROTECTED, "docs/vm.py")
    commit(lab.forgejo, "Move", {})

    with pytest.raises(RuntimeError, match=PROTECTED):
        show(lab)


def test_mode_change_of_an_inside_only_file_is_refused(lab):
    (lab.forgejo / INSIDE).chmod(0o755)
    commit(lab.forgejo, "Mode", {})

    with pytest.raises(RuntimeError, match=INSIDE):
        show(lab)


@pytest.mark.parametrize("check", ["pending", "failure", None])
def test_check_that_has_not_passed_is_refused_after_showing_everything(
    lab, capsys, check
):
    commit(lab.forgejo, "Inside", {INSIDE: "new\n"})
    lab.check = check

    with pytest.raises(RuntimeError, match="campo/check"):
        show(lab)

    output = capsys.readouterr().out
    assert "Check result: not passed" in output
    assert "Newest Paperclip database backup" in output


def test_every_reason_is_reported_together(lab):
    commit(lab.forgejo, "Protected", {PROTECTED: "new\n"})
    (lab.host / INSIDE).write_text("local\n")
    lab.check = "failure"

    with pytest.raises(RuntimeError) as refusal:
        show(lab)

    assert str(refusal.value).count("\n- ") == 3


def test_control_characters_from_the_sandbox_are_escaped(lab, capsys):
    commit(lab.forgejo, "Harmless\x1b[2K\u202e", {"docs/a\x1b[2K\nb.md": "x\n"})

    show(lab)

    output = capsys.readouterr().out
    assert "\x1b" not in output
    assert "\u202e" not in output
    assert "docs/a\\x1b[2K\\nb.md" in output


def test_nothing_new_is_reported(lab, capsys):
    assert show(lab) is None
    assert "already runs" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("servers", "found", "expected"),
    [
        (b"", b"", "Paperclip isn't running"),
        (b"server\n", b"", "none found"),
        (b"server\n", None, "could not be read"),
    ],
)
def test_missing_backup_information_is_named(
    lab, monkeypatch, servers, found, expected
):
    def guest(*args, **_kwargs):
        if args[1] == "ps":
            return servers
        if found is None:
            raise subprocess.CalledProcessError(1, args)
        return found

    monkeypatch.setattr(lab.sandbox, "guest", guest)

    assert expected in update.backup_age(lab.sandbox)


def test_command_line_reaches_the_update(lab, monkeypatch, tmp_path):
    seen = []
    monkeypatch.setattr(update, "show", lambda *args: seen.append(args[1:]))
    args = argparse.Namespace(
        action="update", repo="campo", file=tmp_path, name="fixture"
    )

    cli.dispatch(lab.sandbox, args)
    lab.sandbox.pending.write_text("{}")
    with pytest.raises(RuntimeError, match="outstanding apply"):
        cli.dispatch(lab.sandbox, args)

    assert seen == [("campo", tmp_path)]
