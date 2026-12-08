"""Synthetic endpoint contract tests for the trusted Forgejo reconciler."""

import base64
import json
import os
import runpy
import shutil
import subprocess
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from uuid import UUID

import pytest

RECIPE = (
    Path(__file__).resolve().parents[1] / "recipes/forgejo-agent-access/reconcile.py"
)
MODULE = runpy.run_path(str(RECIPE))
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
        self.drift = False
        self.scopes = ["write:repository", "write:issue"]
        self.dashboard_failure = None
        self.files = {}

    def hermes(self, method, path, data):
        if self.dashboard_failure == "unavailable":
            return 503, {}
        if method == "GET" and path == "/api/profiles":
            return 200, [
                {"name": name, "description": row[0]}
                for name, row in self.profiles.items()
            ]
        if method == "POST" and path.startswith("/api/fs/write-text?profile="):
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
            if data["scopes"] != ["write:repository", "write:issue"]:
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
        if path.startswith("/teams/"):
            _, _, team, *parts = path.split("/")
            if not parts:
                permission = "write" if team == "1" else "read"
                return 200, {
                    "permission": permission,
                    "includes_all_repositories": self.drift,
                    "can_create_org_repo": False,
                    "units_map": {"repo.code": permission, "repo.pulls": "write"},
                }
            if parts[0].startswith("repos?"):
                return 200, (
                    [{"full_name": "fixture-org/project", "private": True}]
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
        can_push = ("1", match[1]) in self.members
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
            self.send_response(status)
            self.end_headers()
            if response is not None:
                self.wfile.write(json.dumps(response).encode())

        do_GET = do_POST = do_PUT = do_DELETE = dispatch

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


def test_lifecycle_retry_drift_outage_and_version_fencing(service, tmp_path):
    fixture, origin = service
    dev = reconciler(service)
    policy = lifecycle_policy(tmp_path, origin)
    assert invoke_hook(policy, lifecycle_request("terminating", 2)) == "complete"
    prepare = lifecycle_request("preparing", 1)
    prepare["binding"]["dashboard"] = "http://127.0.0.1:1"
    assert invoke_hook(policy, prepare) == "pending"
    assert not fixture.accounts

    prepare["binding"]["dashboard"] = origin
    fixture.dashboard_failure = "write"
    assert invoke_hook(policy, prepare) == "pending"
    assert KEY not in fixture.profiles[dev.e.profile][1]
    fixture.dashboard_failure = None
    assert invoke_hook(policy, prepare) == "complete"
    assert invoke_hook(policy, prepare) == "complete"
    token = fixture.profiles[dev.e.profile][1][KEY]
    assert dev.usable(token)
    assert fixture.last_token_id == 2

    # Retirement retains the original grant after the site policies change.
    update_policy(policy, companies={}, hermesPolicyFile="/unavailable")
    fixture.dashboard_failure = "unavailable"
    terminate = lifecycle_request("terminating", 2)
    assert invoke_hook(policy, terminate) == "pending"
    assert not fixture.members
    assert not fixture.tokens
    assert not dev.usable(token)
    assert KEY in fixture.profiles[dev.e.profile][1]
    assert invoke_hook(policy, prepare) == "pending"
    assert (
        invoke_hook(policy, lifecycle_request("terminating", 2, operation=8))
        == "pending"
    )

    fixture.dashboard_failure = None
    assert invoke_hook(policy, terminate) == "complete"
    assert invoke_hook(policy, terminate) == "complete"
    assert invoke_hook(policy, lifecycle_request("preparing", 3)) == "pending"
    assert dev.e.login in fixture.accounts
    assert KEY not in fixture.profiles[dev.e.profile][1]


def lifecycle_policy(tmp_path, origin):
    operator, dashboard, seed = (
        tmp_path / name for name in ("operator", "dashboard", "seed")
    )
    for path, value in (
        (operator, "synthetic-operator"),
        (dashboard, "synthetic-hermes"),
        (seed, "synthetic test seed, never a real credential"),
    ):
        path.touch(mode=0o600)
        path.write_text(value)
    state = tmp_path / "state"
    state.mkdir(mode=0o700)
    hermes_policy = tmp_path / "hermes-policy.json"
    hermes_policy.write_text(
        json.dumps(
            {
                "companyId": COMPANY,
                "projectId": PROJECT,
                "gatewayHost": "http://127.0.0.1",
                "slots": [
                    {
                        "port": 18642,
                        "adminUrl": origin,
                        "adminTokenFile": str(dashboard),
                    }
                ],
            }
        )
    )
    path = tmp_path / "policy.json"
    path.write_text(
        json.dumps(
            {
                **POLICY,
                "forgejoOrigin": origin,
                "operatorTokenFile": str(operator),
                "setupSeedFile": str(seed),
                "stateDirectory": str(state),
                "hermesPolicyFile": str(hermes_policy),
                "companies": {
                    COMPANY: {
                        PROJECT: {
                            **POLICY["companies"][COMPANY][PROJECT],
                            "roles": {"engineer": "developer", "qa": "reviewer"},
                        }
                    }
                },
            }
        )
    )
    return path


def update_policy(policy, **patch):
    policy.write_text(json.dumps({**json.loads(policy.read_text()), **patch}))


def lifecycle_request(phase, version, operation=7):
    return {
        "companyId": COMPANY,
        "agentId": DEVELOPER,
        "operationId": str(UUID(int=operation)),
        "version": version,
        "phase": phase,
        "binding": {
            "role": "engineer",
            "profile": f"paperclip-{DEVELOPER}",
            "gateway": f"http://127.0.0.1:18642/p/paperclip-{DEVELOPER}",
            "dashboard": None,
        },
    }


def invoke_hook(policy, request):
    node = shutil.which("node")
    assert node is not None
    hook = RECIPE.with_name("lifecycle.mjs").as_uri()
    script = """
        const { createOnAgentLifecycle } = await import(process.argv[1]);
        const callback = createOnAgentLifecycle({python: process.argv[2], policy: process.argv[3]});
        console.log(JSON.stringify(await callback(JSON.parse(process.argv[4]))));
    """
    result = subprocess.run(  # noqa: S603 -- local lifecycle contract, no shell or real credentials
        [
            node,
            "--input-type=module",
            "-e",
            script,
            hook,
            sys.executable,
            str(policy),
            json.dumps(request),
        ],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    response = json.loads(result.stdout)
    assert response["operationId"] == request["operationId"]
    assert response["version"] == request["version"]
    return response["status"]


def test_git_credential_helper_is_a_profile_git_config_without_the_token(service):
    fixture, _ = service
    dev = reconciler(service)
    dev.git_origin = "http://forgejo:3000"
    dev.enroll()
    env = fixture.profiles[dev.e.profile][1]
    text = fixture.files[dev.e.profile, dev.git_config_path]
    assert text.startswith('[credential "http://forgejo:3000"]')
    assert dev.e.login in text
    assert f"${KEY}" in text
    assert env[KEY] not in text
    assert not any(name.startswith("GIT_CONFIG") for name in env)
    dev.retire()
    assert fixture.files[dev.e.profile, dev.git_config_path] == ""


def test_hermes_env_writer_refuses_git_config_names_so_enrollment_never_uses_them():
    config = pytest.importorskip("hermes_cli.config")
    with pytest.raises(ValueError, match="denylist"):
        config.validate_env_var_name_for_write("GIT_CONFIG_COUNT")


def test_git_config_makes_git_sign_in_with_the_env_token(service, tmp_path):
    dev = reconciler(service)
    dev.git_origin = "http://forgejo:3000"
    path = tmp_path / "gitconfig"
    path.write_text(dev.git_config)
    env = {"GIT_CONFIG_GLOBAL": str(path), "GIT_CONFIG_NOSYSTEM": "1", KEY: "t" * 40}
    result = subprocess.run(  # noqa: S603
        ["git", "credential", "fill"],  # noqa: S607
        input="protocol=http\nhost=forgejo:3000\n\n",
        capture_output=True,
        text=True,
        env={**os.environ, **env},
        check=False,
        timeout=10,
    )
    assert f"username={dev.e.login}" in result.stdout
    assert "password=" + "t" * 40 in result.stdout


def test_token_with_missing_scope_is_reissued(service):
    fixture, _ = service
    dev = reconciler(service)
    dev.enroll()
    assert fixture.last_token_id == 1
    fixture.scopes = ["write:repository"]  # as listed for a token from before CAM-20
    dev.enroll()
    assert fixture.last_token_id == 2
    fixture.scopes = ["write:repository", "write:issue"]
    dev.enroll()
    assert fixture.last_token_id == 2
    assert dev.usable(fixture.profiles[dev.e.profile][1][KEY])
