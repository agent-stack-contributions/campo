"""`campo sandbox update` applies exactly the commit whose ID the owner types."""

import argparse
import builtins
import subprocess
from unittest.mock import Mock

import pytest

from control_plane.sandbox import (
    cli,
    diagnostics,
    lifecycle,
    preflight,
    runner_memory,
    settings,
    tidy,
    tool_preflight,
    update,
    update_idle,
    upgrade,
)
from control_plane.sandbox.handoff import git
from tests.test_sandbox_update_show import INSIDE, commit, lab  # noqa: F401


@pytest.fixture
def host(lab, monkeypatch):  # noqa: F811
    """The real `apply`, with the VM and its tools replaced."""
    load, applied = lab.real_settings
    monkeypatch.setattr(lifecycle, "sandbox_settings", load)
    monkeypatch.setattr(settings, "applied", applied)
    lab.file = lab.sandbox.state.parent / "work.yml"
    # A stale pin in the file must not win over the confirmed commit.
    lab.file.write_text(f'revision: "{lab.applied}"\n')
    lab.new = commit(lab.forgejo, "Inside", {INSIDE: "new\n"})
    lab.steps = Mock()
    lab.steps.inputs.return_value = None
    for target, name in (
        (preflight, "require"),
        (tool_preflight, "check"),
        (tidy, "after_apply"),
        (diagnostics, "remove_release"),
        (lifecycle, "print_apply_result"),
    ):
        monkeypatch.setattr(target, name, Mock())
    monkeypatch.setattr(lifecycle, "preflight_models", lambda _target: {})
    monkeypatch.setattr(
        diagnostics, "collect", Mock(return_value=lab.sandbox.state.parent)
    )
    monkeypatch.setattr(update_idle, "probe", lab.steps.idle)
    monkeypatch.setattr(upgrade, "inputs", lab.steps.inputs)
    monkeypatch.setattr(lifecycle, "activate", lab.steps.activate)
    monkeypatch.setattr(runner_memory, "restore", lab.steps.runner)
    for name in (
        "validate_revision",
        "run",
        "boot",
        "resume",
        "check_ready",
        "urls",
    ):
        monkeypatch.setattr(lab.sandbox, name, getattr(lab.steps, name))
    monkeypatch.setattr(
        lifecycle,
        "shutdown_for_snapshot",
        lambda _lab: lab.steps.shutdown_for_snapshot(),
    )
    monkeypatch.setattr(lab.sandbox, "instance_status", lambda: "Stopped")
    return lab


def answer(monkeypatch, reply):
    def ask(_prompt):
        value = reply()
        if isinstance(value, BaseException):
            raise value
        return value

    monkeypatch.setattr(builtins, "input", ask)


def run(host):
    update.run(host.sandbox, "campo", host.file, host.host)


def test_the_confirmed_commit_is_applied_although_main_moved(host, monkeypatch, capsys):
    def reply():
        commit(host.forgejo, "Later", {INSIDE: "later\n"})
        return f" {host.new}\n"

    answer(monkeypatch, reply)

    run(host)

    assert git(host.forgejo, "rev-parse", "main") != host.new
    assert host.sandbox.read()["revision"] == host.new
    assert host.steps.activate.call_args.args[1]["revision"] == host.new
    host.steps.runner.assert_called_once()
    assert f"campo-fixture now runs {host.new}." in capsys.readouterr().out


@pytest.mark.parametrize("reply", ["", "y", "short", "other", EOFError()])
def test_anything_but_the_commit_id_changes_nothing(host, monkeypatch, reply):
    replies = {"short": host.new[:12], "other": host.applied}
    if isinstance(reply, str):
        reply = replies.get(reply, reply)
    answer(monkeypatch, lambda: reply)
    state = host.sandbox.state.read_bytes()

    with pytest.raises(RuntimeError, match=r"didn't match\. Nothing was changed"):
        run(host)

    assert host.sandbox.state.read_bytes() == state
    assert not host.steps.mock_calls


def test_check_that_fails_during_the_prompt_stops_the_update(host, monkeypatch):
    def reply():
        host.check = "failure"
        return host.new

    answer(monkeypatch, reply)

    with pytest.raises(RuntimeError, match="is failure, not success"):
        run(host)

    assert not host.steps.mock_calls


def test_sandbox_that_is_no_longer_idle_is_left_alone(host, monkeypatch):
    answer(monkeypatch, lambda: host.new)
    host.steps.idle.side_effect = RuntimeError("Update refused: a run is live.")

    with pytest.raises(RuntimeError, match="a run is live") as failure:
        run(host)

    assert f"on the previous version, {host.applied}" in str(failure.value)
    assert [call[0] for call in host.steps.mock_calls] == ["idle"]


def test_failed_apply_restores_and_names_the_old_version(host, monkeypatch):
    answer(monkeypatch, lambda: host.new)
    host.steps.activate.side_effect = subprocess.CalledProcessError(1, "deploy")

    with pytest.raises(RuntimeError, match="previous sandbox was restored") as failure:
        run(host)

    assert f"on the previous version, {host.applied}" in str(failure.value)
    assert host.sandbox.read()["revision"] == host.applied
    assert not host.sandbox.pending.exists()
    host.steps.resume.assert_called_once()
    host.steps.runner.assert_not_called()


def test_failed_restore_says_how_to_recover(host, monkeypatch):
    answer(monkeypatch, lambda: host.new)
    host.steps.activate.side_effect = RuntimeError("deploy failed")
    host.steps.resume.side_effect = RuntimeError("resume failed")

    with pytest.raises(RuntimeError, match="Recovery also failed") as failure:
        run(host)

    assert "sandbox recover fixture" in str(failure.value)
    assert host.applied in str(failure.value)


def test_runner_that_does_not_come_back_names_the_new_version(host, monkeypatch):
    answer(monkeypatch, lambda: host.new)
    host.steps.runner.side_effect = RuntimeError("the Runner VM did not come back")

    with pytest.raises(RuntimeError, match="did not come back") as failure:
        run(host)

    assert f"campo-fixture now runs {host.new}." in str(failure.value)


def test_settings_edited_during_the_prompt_are_not_applied(host, monkeypatch):
    def reply():
        host.file.write_text(f'revision: "{host.applied}"\nvm: {{memory_gib: 24}}\n')
        return host.new

    answer(monkeypatch, reply)

    with pytest.raises(RuntimeError, match=r"changed while the prompt waited"):
        run(host)

    assert not host.steps.mock_calls


def test_settings_edited_after_the_display_are_not_applied(host, monkeypatch):
    def edit(_lab):
        host.file.write_text(f'revision: "{host.applied}"\nvm: {{memory_gib: 24}}\n')
        return "1 h 0 min old"

    monkeypatch.setattr(update, "backup_age", edit)
    answer(monkeypatch, lambda: host.new)

    with pytest.raises(RuntimeError, match=r"changed while the prompt waited"):
        run(host)

    assert not host.steps.mock_calls


def test_failed_journal_removal_still_names_the_new_version(host):
    host.sandbox.pending.write_text("{}")

    message = update.after_failure(host.sandbox, host.new, host.applied)

    assert message == f"campo-fixture now runs {host.applied}."


@pytest.mark.parametrize("source", ["local", "registry"])
def test_update_takes_the_image_source_like_apply(host, monkeypatch, source):
    monkeypatch.delenv("CAMPO_BUILD_LOCAL", raising=False)
    monkeypatch.setenv("CAMPO_IMAGE_SOURCE", source)
    monkeypatch.setattr(update, "run", Mock())
    args = argparse.Namespace(
        action="update", repo="campo", file=host.file, name="fixture"
    )

    cli.dispatch(host.sandbox, args)

    assert host.sandbox.image_source == source


def test_nothing_new_asks_nothing(lab, monkeypatch):  # noqa: F811
    monkeypatch.setattr(builtins, "input", Mock(side_effect=AssertionError))

    update.run(lab.sandbox, "campo", lab.host / "work.yml", lab.host)
