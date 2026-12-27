"""Where the host holds and releases new runs around an update."""

import subprocess

import pytest

from control_plane.sandbox import hold, lifecycle, restore
from control_plane.sandbox.hold_guest import NO_HOLD_EXIT
from tests.test_sandbox_update_apply import answer, host, run  # noqa: F401
from tests.test_sandbox_update_show import lab  # noqa: F401


@pytest.fixture
def held(host, monkeypatch, real_hold):  # noqa: F811
    """The real hold around the real `apply`; only the guest script is replaced."""

    def guest(_lab, action, _timeout, **_kwargs):
        getattr(host.steps, action)()

    monkeypatch.setattr(hold, "run_guest", guest)
    answer(monkeypatch, lambda: host.new)
    return host


def actions(lab_):
    wanted = {"hold", "seal", "shutdown_for_snapshot", "activate", "release"}
    return [call[0] for call in lab_.steps.mock_calls if call[0] in wanted]


def pin_new(lab_):
    """Point the YAML at the new commit, so a plain apply is an upgrade."""
    lab_.file.write_text(f'revision: "{lab_.new}"\n')


def test_success_holds_before_the_snapshot_and_releases_at_the_end(held):
    run(held)

    assert actions(held) == [
        "hold",
        "seal",
        "shutdown_for_snapshot",
        "activate",
        "release",
    ]
    assert not hold.record(held.sandbox).exists()


def test_a_refused_hold_changes_nothing_and_releases(held):
    held.steps.hold.side_effect = subprocess.CalledProcessError(1, "hold")

    with pytest.raises(RuntimeError, match="Update refused"):
        run(held)

    assert actions(held) == ["hold", "release"]
    assert not hold.record(held.sandbox).exists()


def test_a_server_without_holds_is_updated_without_one(held, capsys):
    held.steps.hold.side_effect = subprocess.CalledProcessError(NO_HOLD_EXIT, "hold")

    run(held)

    assert actions(held) == ["hold", "shutdown_for_snapshot", "activate"]
    assert "NOT held" in capsys.readouterr().out


def test_a_failed_update_releases_only_after_the_restore(held):
    held.steps.activate.side_effect = RuntimeError("deploy failed")

    with pytest.raises(RuntimeError, match="previous sandbox was restored"):
        run(held)

    assert actions(held)[-2:] == ["activate", "release"]
    assert held.steps.mock_calls[-1][0] == "release"


def test_a_kept_failure_stays_held_until_recover(held, capsys):
    held.steps.activate.side_effect = RuntimeError("deploy failed")
    pin_new(held)

    with pytest.raises(RuntimeError, match="new runs are held"):
        lifecycle.apply(held.sandbox, held.file, keep_failed=True)

    assert "release" not in actions(held)
    restore.recover(held.sandbox)

    assert actions(held)[-1] == "release"
    assert not hold.record(held.sandbox).exists()


def test_a_command_that_died_before_the_snapshot_is_recovered(held):
    hold.begin(held.sandbox)  # Then the process is killed: nothing is journalled.

    restore.recover(held.sandbox)

    assert actions(held) == ["hold", "release"]
    held.steps.resume.assert_called_once()
    assert not hold.record(held.sandbox).exists()


def test_a_command_that_died_after_the_snapshot_is_recovered(held, monkeypatch):
    # A killed process runs no cleanup of its own.
    held.steps.activate.side_effect = KeyboardInterrupt
    monkeypatch.setattr(lifecycle, "fail_update", lambda *_a, **_k: None)
    pin_new(held)
    with pytest.raises(KeyboardInterrupt):
        lifecycle.apply(held.sandbox, held.file)
    assert held.sandbox.pending.exists()
    assert "release" not in actions(held)

    restore.recover(held.sandbox)

    assert actions(held)[-1] == "release"


def test_a_release_that_fails_keeps_the_record_and_names_recover(held):
    held.steps.release.side_effect = subprocess.CalledProcessError(1, "release")

    with pytest.raises(RuntimeError, match="sandbox recover fixture"):
        run(held)

    assert hold.record(held.sandbox).exists()
    # The failed release must not strand the Runner VM: restore still ran.
    held.steps.runner.assert_called_once()


def test_a_release_and_restore_that_both_fail_still_name_recover(held, capsys):
    held.steps.release.side_effect = subprocess.CalledProcessError(1, "release")
    held.steps.runner.side_effect = RuntimeError("the Runner VM did not come back")

    # The restore error wins, so the deferred release error is never raised;
    # it must already have been printed.
    with pytest.raises(RuntimeError, match="did not come back"):
        run(held)

    assert "sandbox recover fixture" in capsys.readouterr().out
    assert hold.record(held.sandbox).exists()
