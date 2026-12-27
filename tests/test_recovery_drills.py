"""Quality's three recovery drills, run on disposable fixtures.

These change state (a retried create, a full apply, a rejected proposal), so they belong
here and not in live `./campo sandbox doctor`, which only reads. Each drill returns the
problems it found by name. The real code must return none, and a deliberately broken
double must return the named problem, so a drill that can't fail would be caught here.
"""

import json
from pathlib import Path
from typing import Any

import pytest

from control_plane.sandbox import cli, handoff, lifecycle, services, sync_review, team

OLD = "a" * 40
HEAD = "b" * 40
PULL = {"number": 7, "head": {"sha": HEAD}}
DUPLICATE_REVIEW = "duplicate-review-after-timeout"
PRIMARY_DOWN = "apply-while-primary-model-down"
REJECTED_SYNC = "one-step-sync-after-rejected-proposal"


class Paperclip(services.Api):
    """Creates an issue, then loses the reply once, like a timed-out review request."""

    def __init__(self, *, replays_keys: bool) -> None:
        super().__init__("http://127.0.0.1:3100")
        self.replays_keys = replays_keys
        self.issues: dict[str, dict[str, Any]] = {}
        self.lose_reply = True

    def object(self, path: str) -> dict[str, Any]:
        return {"leadAgentId": "lead"}

    def call(self, path, body=None, *, method=None, form=False):
        key = body["idempotencyKey"] if self.replays_keys else f"{len(self.issues)}"
        if key not in self.issues:
            self.issues[key] = {
                "id": f"t{len(self.issues)}",
                "projectId": body["projectId"],
                "status": "todo",
            }
        if self.lose_reply:
            self.lose_reply = False
            raise TimeoutError("timed out waiting for Paperclip's reply")
        return self.issues[key]


def duplicate_review_drill(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, replays_keys: bool
) -> list[str]:
    (tmp_path / team.POLICY).write_text(
        json.dumps({"companyId": "c", "projectId": "p"})
    )
    api = Paperclip(replays_keys=replays_keys)
    monkeypatch.setattr(team, "paperclip_owner", lambda directory, managed: api)
    with pytest.raises(TimeoutError):
        sync_review.request(tmp_path, "app", PULL, OLD, HEAD)
    retried = sync_review.request(tmp_path, "app", PULL, OLD, HEAD)
    problems = []
    if len(api.issues) != 1:
        problems.append(f"{DUPLICATE_REVIEW}: {len(api.issues)} review tasks exist")
    if retried is None or retried["id"] != "t0":
        problems.append(f"{DUPLICATE_REVIEW}: the retry did not return the first task")
    return problems


def test_a_retried_review_request_after_a_timeout_creates_no_duplicate(
    tmp_path, monkeypatch
):
    assert duplicate_review_drill(tmp_path, monkeypatch, replays_keys=True) == []


def test_the_duplicate_review_drill_names_a_server_that_ignores_the_key(
    tmp_path, monkeypatch
):
    problems = duplicate_review_drill(tmp_path, monkeypatch, replays_keys=False)
    assert problems[0] == f"{DUPLICATE_REVIEW}: 2 review tasks exist"


MODELS = """\
models:
  local: {name: local-model, port: 18818, fallback: gateway}
  gateway: {name: deepseek, port: 19439, api_key_file: gateway.key}
default_model: gateway
agent_models: {lead: local}
"""


@pytest.fixture
def lab(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    sandbox = cli.Sandbox("unused-lima", tmp_path, "campo-test")
    for name in (
        "boot",
        "check_ready",
        "validate_revision",
        "stage_source",
        "upload_bundle",
        "urls",
        "resume",
        "manage",
    ):
        monkeypatch.setattr(sandbox, name, lambda *args, **kwargs: None)
    monkeypatch.setattr(
        "control_plane.sandbox.update_idle.probe", lambda *_args, **_kwargs: None
    )
    monkeypatch.setattr(lifecycle, "shutdown_for_snapshot", lambda _lab: None)
    monkeypatch.setattr(sandbox, "instance_status", lambda: None)
    monkeypatch.setattr(sandbox, "checkout_revision", lambda: OLD)
    monkeypatch.setattr(
        "control_plane.sandbox.access.directory", lambda *args: tmp_path
    )
    return sandbox


def apply_with_primary_down(
    lab: cli.Sandbox, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, down: str
) -> list[str]:
    (tmp_path / "gateway.key").write_text("fixture-gateway-key\n")
    (tmp_path / "gateway.key").chmod(0o600)
    path = tmp_path / "work.yml"
    path.write_text(f'revision: "{OLD}"\n{MODELS}')

    def answering(name, *args):
        if name == down:
            raise RuntimeError(f"Start your OpenAI-compatible model server for {name}.")

    monkeypatch.setattr(lifecycle, "check_host_model", answering)
    try:
        lifecycle.apply(lab, path)
    except RuntimeError as error:
        return [f"{PRIMARY_DOWN}: apply stopped: {error}"]
    problems = []
    if lab.read()["revision"] != OLD:
        problems.append(f"{PRIMARY_DOWN}: apply did not record the revision")
    if lab.pending.exists():
        problems.append(f"{PRIMARY_DOWN}: apply left an unfinished journal")
    return problems


def test_apply_converges_while_the_primary_model_is_down(
    lab, tmp_path, monkeypatch, capsys
):
    assert apply_with_primary_down(lab, tmp_path, monkeypatch, down="local-model") == []
    assert "Agents use deepseek until it does." in capsys.readouterr().err
    # Converged means a second apply has nothing left to do.
    lifecycle.apply(lab, tmp_path / "work.yml")
    assert not lab.pending.exists()


def test_the_primary_down_drill_names_a_failed_apply_when_the_fallback_is_down(
    lab, tmp_path, monkeypatch
):
    problems = apply_with_primary_down(lab, tmp_path, monkeypatch, down="deepseek")
    assert len(problems) == 1
    assert problems[0].startswith(f"{PRIMARY_DOWN}: apply stopped: ")
    assert "deepseek" in problems[0]


def repository(path):
    path.mkdir()
    handoff.git(path, "init", "--initial-branch=main")
    handoff.git(path, "config", "user.name", "Local fixture")
    handoff.git(path, "config", "user.email", "local@example.test")
    (path / "README").write_text("Original revision\n")
    handoff.git(path, "add", "README")
    handoff.git(path, "commit", "-m", "Starting revision")
    return path


def test_one_sync_recovers_from_a_rejected_proposal(tmp_path, monkeypatch):
    checkout = repository(tmp_path / "checkout")
    base = handoff.git(checkout, "rev-parse", "HEAD")
    handoff.git(checkout, "commit", "--allow-empty", "-m", "Rejected revision")
    rejected = handoff.git(checkout, "rev-parse", "HEAD")
    handoff.git(checkout, "commit", "--allow-empty", "-m", "Corrected revision")
    corrected = handoff.git(checkout, "rev-parse", "HEAD")
    lab = cli.Sandbox("limactl", tmp_path, "campo-fixture")
    lab.state.write_text(json.dumps({"instance_id": "fixture"}))
    lab.repository_state.mkdir()
    record = lab.repository_state / "app.json"
    binding = {"base": base, "operation": "fixture", "ready": True}
    # The team requested changes: the pull request for `rejected` is closed, unmerged.
    record.write_text(json.dumps({**binding, "pending": rejected}))
    server: list[tuple[str, tuple[str, ...]]] = []

    def transfer(action, alias, commit, operation, *revisions, upload):
        head, *pending = revisions
        server.append((head, tuple(pending)))
        if head == corrected:
            return json.dumps(
                {"head": head, "merged": False, "owner": "owner", "number": 2}
            )
        return json.dumps({"head": head, "merged": False, "closed": True})

    monkeypatch.setattr(lab, "repo", transfer)
    handoff.sync(lab, "app", checkout, corrected)  # the single recovery step
    problems = []
    if server != [(corrected, (rejected,))]:
        problems.append(f"{REJECTED_SYNC}: the step did not retire the rejection")
    state = json.loads(record.read_text())
    if state != {**binding, "pending": corrected}:
        problems.append(f"{REJECTED_SYNC}: pending is {state.get('pending')}")
    assert problems == []
    # The rejected head never moved the base, so the proposal can still be retried.
    record.write_text(json.dumps({**binding, "pending": rejected}))
    handoff.sync(lab, "app", checkout, rejected)
    assert json.loads(record.read_text()) == binding
