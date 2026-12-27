"""Only a commit whose newest `campo/check` is `success` may be applied."""

import io
import json
from types import SimpleNamespace

import pytest

from control_plane.sandbox import cli, forge, services, update_check

COMMIT = "a" * 40
OTHER = "b" * 40


def status(number, state, context="campo/check"):
    return {"id": number, "context": context, "status": state}


@pytest.fixture
def lab(tmp_path, monkeypatch, capsys):
    """A sandbox whose transfer runs the real guest command on saved statuses."""
    lab = cli.Sandbox("limactl", tmp_path, "campo-fixture")
    lab.state.write_text(json.dumps({"instance_id": "a" * 32}))
    lab.repository_state.mkdir()
    (lab.repository_state / "app.json").write_text(
        json.dumps({"base": OTHER, "operation": "fixture", "ready": True})
    )
    statuses: dict[str, list[dict[str, object]]] = {}
    monkeypatch.setattr(forge, "PRIVATE", tmp_path)
    monkeypatch.setattr(
        forge, "local_forge", lambda port: services.Api(f"http://127.0.0.1:{port}")
    )
    monkeypatch.setattr(forge.Repository, "require_actions_policy", lambda _self: None)
    monkeypatch.setattr(
        forge.Repository,
        "pages",
        lambda _self, path: statuses.get(path.split("/")[2], []),
    )

    def transfer(action, alias, commit, *extra):
        arguments = ["forge", action, "3000", alias, commit, "unused.bundle"]
        monkeypatch.setattr("sys.argv", arguments)
        monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(extra)))
        forge.main()
        return capsys.readouterr().out

    monkeypatch.setattr(lab, "repo", transfer)
    return SimpleNamespace(sandbox=lab, statuses=statuses)


@pytest.mark.parametrize(
    "rows",
    [
        [status(1, "success")],
        [status(1, "failure"), status(2, "success")],
        # Forgejo's order doesn't matter, and other contexts don't count.
        [status(3, "failure", "campo/docs"), status(2, "success"), status(1, "error")],
    ],
)
def test_the_newest_success_on_the_commit_passes(lab, rows):
    lab.statuses[COMMIT] = rows
    update_check.require_passing_check(lab.sandbox, "app", COMMIT)


@pytest.mark.parametrize("state", ["pending", "failure", "error", "warning", ""])
def test_any_other_newest_state_is_refused(lab, state):
    lab.statuses[COMMIT] = [status(2, state), status(1, "success")]
    with pytest.raises(RuntimeError, match=f"is {state}, not success"):
        update_check.require_passing_check(lab.sandbox, "app", COMMIT)


@pytest.mark.parametrize("rows", [[], [status(1, "success", "other")]])
def test_a_missing_result_is_refused(lab, rows):
    lab.statuses[COMMIT] = rows
    with pytest.raises(RuntimeError, match="no campo/check result"):
        update_check.require_passing_check(lab.sandbox, "app", COMMIT)


def test_a_success_on_another_commit_is_refused(lab):
    lab.statuses[OTHER] = [status(1, "success")]
    with pytest.raises(RuntimeError, match="no campo/check result"):
        update_check.require_passing_check(lab.sandbox, "app", COMMIT)


def test_an_answer_about_another_commit_is_refused(lab, monkeypatch):
    answer = json.dumps({"commit": OTHER, "check": "success"})
    monkeypatch.setattr(lab.sandbox, "repo", lambda *_args: answer)
    with pytest.raises(RuntimeError, match="does not match the requested commit"):
        update_check.require_passing_check(lab.sandbox, "app", COMMIT)


@pytest.mark.parametrize("commit", ["main", COMMIT[:12], ""])
def test_only_a_full_commit_id_is_accepted(lab, commit):
    with pytest.raises(ValueError, match="Git object ID"):
        update_check.require_passing_check(lab.sandbox, "app", commit)


def test_an_unfinished_or_unknown_import_is_refused(lab):
    with pytest.raises(ValueError, match="Import other before"):
        update_check.require_passing_check(lab.sandbox, "other", COMMIT)
    record = lab.sandbox.repository_state / "app.json"
    record.write_text(json.dumps({"base": OTHER, "operation": "x", "ready": False}))
    with pytest.raises(ValueError, match="Finish importing app"):
        update_check.require_passing_check(lab.sandbox, "app", COMMIT)
