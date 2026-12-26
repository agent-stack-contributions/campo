"""Synthetic endpoint contract tests for the trusted Forgejo reconciler."""

import base64
import json
import subprocess
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import import_module
from pathlib import Path
from threading import Thread
from uuid import UUID

import pytest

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


class Fixture:
    def __init__(self):
        self.accounts = {}
        self.profiles = {}
        self.members = set()
        self.tokens = {}
        self.last_token_id = 0
        self.teams = {
            "1": ("fixture-org/project", "write"),
            "2": ("fixture-org/project", "read"),
        }
        # Live teams as they stood before repo.actions: read was granted.
        # Apply must repair these, and a second apply must not touch them.
        self.team_units = {
            "1": {"repo.code": "write", "repo.pulls": "write"},
            "2": {"repo.code": "read", "repo.pulls": "write"},
        }
        self.team_patches = []
        self.team_patch_bodies = []
        self.team_names = {
            "1": "fixture-developers",
            "2": "fixture-reviewers",
            "3": "fixture-second-developers",
            "4": "fixture-second-reviewers",
        }
        self.patch_fail_teams = set()
        # Teams whose PATCH applies but then returns 503 (failed-after-commit).
        self.fail_after_commit_teams = set()
        # (team, 1-based PATCH attempt) -> units_map injected after that PATCH applies.
        self.inject_after_patch_attempts = {}
        self.fail_account_auth = False
        self.on_patch = None
        self.after_patch = None
        # Teams whose next GET after a PATCH returns 503 (once).
        self.get_fail_once_after_patch = set()
        # (team, 1-based PATCH attempt ordinal) -> return 200 without applying.
        self.noop_patch_attempts = set()
        # (team, attempt) -> apply, then send a truncated body with an
        # inflated Content-Length (client sees IncompleteRead).
        self.corrupt_patch_attempts = set()
        self._corrupt_next_response = False
        # Called (fixture, team) before a team GET response is built, so
        # a test can land a concurrent write between two client GETs.
        self.on_team_get = None
        self.fs_write_failure = False
        self._patch_attempts = {}
        self._extra = {
            "drift": False,
            "scopes": list(MODULE["SCOPES"]),
            "files": {},
            "dashboard_failure": None,
        }

    @property
    def dashboard_failure(self):
        return self._extra["dashboard_failure"]

    @dashboard_failure.setter
    def dashboard_failure(self, value):
        self._extra["dashboard_failure"] = value

    @property
    def files(self):
        return self._extra["files"]

    @property
    def drift(self):
        return self._extra["drift"]

    @drift.setter
    def drift(self, value):
        self._extra["drift"] = value

    @property
    def scopes(self):
        return self._extra["scopes"]

    @scopes.setter
    def scopes(self, value):
        self._extra["scopes"] = value

    def hermes(self, method, path, data):
        if self.dashboard_failure == "unavailable":
            return 503, {}
        if method == "GET" and path == "/api/profiles":
            return 200, [
                {"name": name, "description": row[0]}
                for name, row in self.profiles.items()
            ]
        if method == "POST" and path.startswith("/api/fs/write-text?profile="):
            if self.fs_write_failure:
                return 503, {}
            self.files[path.split("=", 1)[1], data["path"]] = data["content"]
            return 200, {"ok": True}
        _, env = self.profiles[data["profile"]]
        if method == "POST" and path == "/api/env/reveal":
            return (
                (200, {"value": env[data["key"]]}) if data["key"] in env else (404, {})
            )
        if method == "PUT" and path == "/api/env":
            if self.dashboard_failure == "write":
                return 503, {}
            if data["key"].startswith(("GIT_CONFIG_", "LD_", "DYLD_")):
                return 400, {}  # Hermes' writer denylist refuses these names
            env[data["key"]] = data["value"]
            return 200, {}
        if method == "DELETE" and path == "/api/env":
            return (200, {}) if env.pop(data["key"], None) else (404, {})
        return 404, {}

    def account_endpoint(self, method, path, data, credential):
        login, password = (
            base64.b64decode(credential.removeprefix("Basic ")).decode().split(":")
        )
        if self.accounts.get(login) != password:
            return 401, {}
        if path == "/user":
            if self.fail_account_auth:
                return 401, {}
            return 200, {"login": login, "is_admin": False}
        route = f"/users/{login}/tokens"
        if method == "GET" and path.split("?")[0] == route:
            rows = [
                {
                    "name": row[0],
                    "id": token_id,
                    "token_last_eight": row[2][-8:],
                    "scopes": self.scopes,
                }
                for token_id, row in self.tokens.items()
                if row[1] == login
            ]
            return 200, rows if path.endswith("page=1") else []
        if method == "POST" and path == route:
            if data["scopes"] != MODULE["SCOPES"]:
                return 400, {}
            self.last_token_id += 1
            token_id = self.last_token_id
            value = f"{token_id:040x}"
            self.tokens[token_id] = (data["name"], login, value, data["repositories"])
            return 201, {"id": token_id, "sha1": value}
        if method == "DELETE" and path.startswith(route + "/"):
            return (
                (204, None)
                if self.tokens.pop(int(path.split("/")[-1]), None)
                else (404, {})
            )
        return 404, {}

    def operator(self, method, path, data):
        if path == "/admin/users" and method == "POST":
            self.accounts[data["username"]] = data["password"]
            return 201, {}
        if path.startswith("/users/"):
            return (200, {}) if path.split("/")[2] in self.accounts else (404, {})
        if path == "/repos/fixture-org/probe":
            return 200, {"full_name": "fixture-org/probe", "private": True}
        if path.startswith("/teams/"):
            return self._team(method, path, data)
        return 404, {}

    def _patch_team(self, team, data):
        # Live Forgejo EditTeamOption requires name; reject nameless or
        # misnamed PATCHes instead of accepting them like before.
        if not isinstance(data, dict) or data.get("name") != self.team_names.get(
            team, f"fixture-team-{team}"
        ):
            return 400, {}
        self.team_patch_bodies.append((team, dict(data)))
        self._patch_attempts[team] = self._patch_attempts.get(team, 0) + 1
        if team in self.patch_fail_teams:
            return 503, {}
        if self.on_patch is not None:
            self.on_patch(self, team)
        self.team_patches.append((team, dict(data.get("units_map", {}))))
        if (
            data.get("units_map") is not None
            and (team, self._patch_attempts[team]) not in self.noop_patch_attempts
        ):
            self.team_units[team] = dict(data["units_map"])
            if (team, self._patch_attempts[team]) in self.corrupt_patch_attempts:
                self._corrupt_next_response = True
        if team in self.fail_after_commit_teams:
            # The write landed, but the caller sees a 503.
            return 503, {}
        injected = self.inject_after_patch_attempts.get(
            (team, self._patch_attempts[team])
        )
        if injected is not None:
            self.team_units[team] = dict(injected)
        if self.after_patch is not None:
            self.after_patch(self, team)
        return None

    def _team(self, method, path, data):
        _, _, team, *parts = path.split("/")
        repository, permission = self.teams[team]
        if not parts:
            if method == "GET" and team in self.get_fail_once_after_patch:
                self.get_fail_once_after_patch.discard(team)
                return 503, {}
            if method == "GET" and self.on_team_get is not None:
                self.on_team_get(self, team)
            if method == "PATCH":
                result = self._patch_team(team, data)
                if result is not None:
                    return result
            units = self.team_units.get(team, {})
            return 200, {
                "name": self.team_names.get(team, f"fixture-team-{team}"),
                "permission": permission,
                "includes_all_repositories": self.drift,
                "can_create_org_repo": False,
                "units_map": dict(units) if isinstance(units, dict) else units,
            }
        if parts[0].startswith("repos?"):
            return 200, (
                [{"full_name": repository, "private": True}]
                if path.endswith("page=1")
                else []
            )
        if parts[0] == "members":
            member = (team, parts[1])
            if method == "PUT":
                self.members.add(member)
                return 204, None
            if method == "DELETE":
                self.members.discard(member)
                return 204, None
            return (200, {}) if member in self.members else (404, {})
        return 404, {}

    def request(self, method, path, data, headers):
        if not path.startswith("/api/v1/"):
            if headers.get("X-Hermes-Session-Token") != "synthetic-hermes":
                return 401, {}
            status, result = self.hermes(method, path, data)
            return status, {"profiles": result} if path == "/api/profiles" else result
        path = path.removeprefix("/api/v1")
        credential = headers.get("Authorization", "")
        if credential == "token synthetic-operator":
            return self.operator(method, path, data)
        if credential.startswith("Basic "):
            return self.account_endpoint(method, path, data, credential)
        match = next(
            (row for row in self.tokens.values() if "token " + row[2] == credential),
            None,
        )
        if match is None:
            return 401, {}
        repo = path.removeprefix("/repos/")
        if not any(repo == f"{r['owner']}/{r['name']}" for r in match[3]):
            return 404, {}
        units = [
            level
            for team, (name, level) in self.teams.items()
            if name == repo and (team, match[1]) in self.members
        ]
        if not units:
            return 404, {}
        can_push = "write" in units
        return 200, {
            "full_name": repo,
            "permissions": {"pull": True, "push": can_push, "admin": False},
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
