"""Synthetic endpoint contract tests for the trusted Forgejo reconciler."""

import json
import subprocess
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import import_module
from pathlib import Path
from threading import Thread
from uuid import UUID

import pytest

from tests.test_forgejo_agent_access_fixture import Fixture

RECIPE = (
    Path(__file__).parents[1] / "components/git-host/forgejo/agent-access/reconcile.py"
)
MODULE = vars(import_module("components.git-host.forgejo.agent-access.reconcile"))
Api, Enrollment, Reconciler, Refusal, KEY = (
    MODULE[key] for key in ("Api", "Enrollment", "Reconciler", "Refusal", "KEY")
)
COMPANY, PROJECT, DEVELOPER, REVIEWER = (str(UUID(int=i)) for i in range(1, 5))
POLICY = {
    "companies": {
        COMPANY: {
            PROJECT: {
                "owner": "fixture-org",
                "repo": "project",
                "teams": {"developer": 1, "reviewer": 2},
            }
        }
    }
}


@pytest.fixture
def service():
    fixture = Fixture()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def dispatch(self):
            raw = self.rfile.read(int(self.headers.get("Content-Length", 0)))
            status, response = fixture.request(
                self.command, self.path, json.loads(raw) if raw else None, self.headers
            )
            body = json.dumps(response).encode() if response is not None else b""
            if fixture._corrupt_next_response:
                fixture._corrupt_next_response = False
                self.send_response(status)
                self.send_header("Content-Length", str(len(body) * 2 + 10))
                self.end_headers()
                self.wfile.write(body[: len(body) // 2])
                self.close_connection = True
                return
            self.send_response(status)
            self.end_headers()
            self.wfile.write(body)

        do_GET = do_POST = do_PUT = do_DELETE = do_PATCH = dispatch

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever)
        thread.start()
        try:
            yield fixture, f"http://127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()
            thread.join()


def reconciler(service, agent=DEVELOPER, role="developer"):
    fixture, origin = service
    e = Enrollment.approved(POLICY, COMPANY, PROJECT, agent, role)
    fixture.profiles[e.profile] = (e.marker, {})
    forge = Api(origin, "Authorization", "token synthetic-operator")
    hermes = Api(origin, "X-Hermes-Session-Token", "synthetic-hermes")
    return Reconciler(forge, hermes, e, b"synthetic test seed, never a real credential")


def test_separate_profiles_retry_and_retirement(service):
    fixture, _ = service
    dev = reconciler(service)
    rev = reconciler(service, REVIEWER, "reviewer")
    dev.enroll()
    rev.enroll()
    dev_token = fixture.profiles[dev.e.profile][1][KEY]
    rev_token = fixture.profiles[rev.e.profile][1][KEY]
    assert dev_token != rev_token
    assert dev.usable(dev_token)
    assert rev.usable(rev_token)
    dev.enroll()
    rev.enroll()
    assert fixture.last_token_id == 2
    status, _ = dev.forge.call(
        "GET",
        "/api/v1/repos/fixture-org/unapproved",
        ok=(404,),
        authorization="token " + dev_token,
    )
    assert status == 404
    dev.retire()
    dev.retire()
    assert not dev.usable(dev_token)
    assert dev.e.login in fixture.accounts
    assert dev.e.profile in fixture.profiles
    assert KEY not in fixture.profiles[dev.e.profile][1]
    assert fixture.profiles[rev.e.profile][1][KEY] == rev_token
    assert rev.usable(rev_token)
    assert fixture.members == {("2", rev.e.login)}


def test_failed_delivery_reuses_account_and_revokes_orphan(service):
    fixture, _ = service
    dev = reconciler(service)
    fixture.dashboard_failure = "write"
    with pytest.raises(Refusal, match="503"):
        dev.enroll()
    orphan = fixture.tokens[1][2]
    fixture.dashboard_failure = None
    dev.enroll()
    assert set(fixture.accounts) == {dev.e.login}
    assert set(fixture.tokens) == {2}
    assert not dev.usable(orphan)


def test_repository_default_and_explicit_role_overrides():
    role = MODULE["repository_role"]
    roles: dict[str, str] = {}
    approved = {"roles": roles, "defaultRole": "developer"}
    assert role(approved, "engineer") == "developer"
    assert role(approved, "general") == "developer"
    roles["qa"] = "reviewer"
    assert role(approved, "qa") == "reviewer"
    del approved["defaultRole"]
    with pytest.raises(Refusal, match="no approved Forgejo team"):
        role(approved, "general")


def test_hire_without_a_repository_does_not_need_forgejo_credentials(tmp_path):
    managed = tmp_path / "managed.json"
    managed.write_text(json.dumps({"companyId": COMPANY, "projectId": PROJECT}))
    state = tmp_path / "state"
    state.mkdir(mode=0o700)
    policy = tmp_path / "forgejo.json"
    policy.write_text(
        json.dumps(
            {
                "stateDirectory": str(state),
                "hermesPolicyFile": str(managed),
                "companies": {},
            }
        )
    )
    assert MODULE["check_setup"](policy, COMPANY, "general") is None


def test_setup_returns_json_when_role_has_no_forgejo_team(service, tmp_path):
    from tests.test_forgejo_agent_access_v2 import lifecycle_policy

    _, origin = service
    policy = lifecycle_policy(tmp_path, origin)
    result = subprocess.run(  # noqa: S603 -- local setup check with synthetic inputs
        [
            sys.executable,
            str(RECIPE),
            "--policy",
            str(policy),
            "--check",
            COMPANY,
            "general",
        ],
        capture_output=True,
        text=True,
        timeout=10,
        check=True,
    )

    assert json.loads(result.stdout) == {
        "error": "The hire's Paperclip role has no approved Forgejo team."
    }


def test_rejects_unapproved_project_profile_collision_and_team_drift(service):
    fixture, _ = service
    with pytest.raises(KeyError):
        Enrollment.approved(POLICY, COMPANY, DEVELOPER, DEVELOPER, "developer")
    dev = reconciler(service)
    fixture.profiles[dev.e.profile] = ("different owner", {})
    with pytest.raises(Refusal, match="ownership"):
        dev.enroll()
    fixture.profiles[dev.e.profile] = (dev.e.marker, {})
    fixture.drift = True
    with pytest.raises(Refusal, match="approved repository"):
        dev.enroll()
    assert not fixture.accounts
    assert not fixture.members
    assert not fixture.tokens


def test_apply_adds_repo_actions_read_only_and_only_once(service):
    fixture, _ = service
    dev = reconciler(service)
    rev = reconciler(service, REVIEWER, "reviewer")
    dev.enroll()
    rev.enroll()
    # Both managed teams, exactly UNITS -- nothing more, nothing else.
    assert fixture.team_patches == [
        ("1", {"repo.code": "write", "repo.pulls": "write", "repo.actions": "read"}),
        ("2", {"repo.code": "read", "repo.pulls": "write", "repo.actions": "read"}),
    ]
    assert fixture.team_units["2"]["repo.code"] == "read"
    # Every PATCH carried the team's current name: live Forgejo's
    # EditTeamOption requires it (review 774).
    assert [(team, body["name"]) for team, body in fixture.team_patch_bodies] == [
        ("1", "fixture-developers"),
        ("2", "fixture-reviewers"),
    ]
    # Already in line: a second apply is a no-op for team units.
    dev.enroll()
    rev.enroll()
    assert len(fixture.team_patches) == 2


def test_apply_does_not_touch_unmanaged_teams(service):
    fixture, _ = service
    fixture.teams["3"] = ("fixture-org/project", "read")
    fixture.team_units["3"] = {"repo.code": "read", "repo.pulls": "read"}
    reconciler(service).enroll()
    assert [team for team, _ in fixture.team_patches] == ["1"]
    assert fixture.team_units["3"] == {"repo.code": "read", "repo.pulls": "read"}
