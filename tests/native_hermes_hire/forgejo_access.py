"""Qualify the installed Forgejo access plugin on two disposable Hermes slots."""

import argparse
import json
import secrets
import tempfile
from pathlib import Path
from urllib.parse import urlparse

import yaml

from .check import PYTHON, RECIPE, eventually
from .managed_isolation import TwoSlots
from .transport import Http, docker

ROOT = RECIPE.parents[1]
ENV_KEY = "CAMPO_FORGEJO_TOKEN"
ORIGIN = "http://127.0.0.1:3300"
REPO = "/api/v1/repos/fixture-org/project"
PLUGIN = "campo.forgejo-agent-access"

CHECK = """
import json, sys
from pathlib import Path
from urllib.parse import urlparse
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from agent.secret_scope import load_env_file

profile, other, origin = sys.argv[1:]
root = Path("/opt/data/profiles")
assert not (root / other / ".env").exists()
assert not Path("/run/secrets/campo-forgejo/operator").exists()
secret = load_env_file(root / profile / ".env")["CAMPO_FORGEJO_TOKEN"]
paths = ("project", "unrelated")
results = []
for repo in paths:
    request = Request(origin + "/api/v1/repos/fixture-org/" + repo,
                      headers={"Authorization": "token " + secret})
    try:
        with urlopen(request, timeout=10) as result:
            body = json.load(result)
            results.append([result.status, body["permissions"]["push"]])
    except HTTPError as failure:
        results.append([failure.code, None])
print(json.dumps(results))
"""


class AccessFixture(TwoSlots):
    def __init__(self, root, args):
        super().__init__(root, args)
        self.access = root / "access.json"
        self.access.write_text("{}")
        self.secrets_dir = root / "forgejo-secrets"
        self.secrets_dir.mkdir(mode=0o700)
        state_dir = root / "state"
        state_dir.mkdir(mode=0o700)
        self.secret("first-dashboard", self.policy.with_name("admin-token").read_text())
        self.secret("second-dashboard", self.second_token.read_text())
        image = yaml.safe_load((ROOT / "config/catalog/components.yml").read_text())[
            "stack_catalog"
        ]["forgejo"]["image"]
        with Path(self.compose[2]).open("a") as env:
            env.write(
                f"CAMPO_FORGEJO_POLICY_FILE={self.access}\n"
                f"CAMPO_FORGEJO_SECRET_DIR={self.secrets_dir}\n"
                f"CAMPO_FORGEJO_STATE_DIR={state_dir}\n"
            )
        compose = root / "forgejo.yml"
        compose.write_text(
            f"""
services:
  server:
    volumes:
      - {json.dumps(str(self.secrets_dir / "first-dashboard") + ":/run/secrets/hermes-admin:ro")}
      - {json.dumps(str(self.secrets_dir / "second-dashboard") + ":/run/secrets/second-hermes-admin:ro")}
  access-forgejo:
    image: {image}
    network_mode: service:server
    environment:
      FORGEJO__security__INSTALL_LOCK: "true"
      FORGEJO__database__DB_TYPE: sqlite3
      FORGEJO__server__HTTP_PORT: "3300"
      FORGEJO__server__ROOT_URL: {ORIGIN}
      FORGEJO__service__DISABLE_REGISTRATION: "true"
"""
        )
        self.compose += (
            "-f",
            str(RECIPE / "forgejo-access.compose.yml"),
            "-f",
            str(compose),
        )

    def secret(self, name, value):
        path = self.secrets_dir / name
        path.touch(mode=0o600)
        path.write_text(value)

    def create_repo(self):
        server = docker(*self.compose, "ps", "-q", "access-forgejo")
        self.forge = Http(self.board.container, 3300)
        eventually(
            "Forgejo", lambda: self.forge.call("/api/healthz"), lambda r: r[0] == 200
        )
        docker(
            "exec",
            server,
            "forgejo",
            "admin",
            "user",
            "create",
            "--username",
            "fixture-owner",
            "--password",
            secrets.token_hex(24),
            "--email",
            "owner@example.test",
            "--admin",
            "--must-change-password=false",
        )
        credential = docker(
            "exec",
            server,
            "forgejo",
            "admin",
            "user",
            "generate-access-token",
            "--username",
            "fixture-owner",
            "--token-name",
            "fixture",
            "--scopes",
            "all",
            "--raw",
        ).splitlines()[-1]
        self.secret("operator", credential)
        self.secret("seed", secrets.token_hex(32))
        self.forge.headers = {"Authorization": "token " + credential}
        self.forge.expect(
            "/api/v1/orgs",
            {"username": "fixture-org", "visibility": "private"},
            status=201,
        )
        for name in ("project", "unrelated"):
            self.forge.expect(
                "/api/v1/orgs/fixture-org/repos",
                {
                    "name": name,
                    "private": True,
                    "auto_init": True,
                    "default_branch": "main",
                },
                status=201,
            )
        return self.teams()

    def teams(self):
        teams = {}
        for role, code in (("developer", "write"), ("reviewer", "read")):
            item = self.forge.expect(
                "/api/v1/orgs/fixture-org/teams",
                {
                    "name": role,
                    "permission": code,
                    "units": ["repo.code", "repo.pulls"],
                    "units_map": {"repo.code": code, "repo.pulls": "write"},
                    "includes_all_repositories": False,
                    "can_create_org_repo": False,
                },
                status=201,
            )
            teams[role] = item["id"]
            self.forge.expect(
                f"/api/v1/teams/{item['id']}/repos/fixture-org/project", {}, "PUT", 204
            )
        return teams

    def install_access(self, project, teams):
        policy = json.loads(self.policy.read_text())
        policy["slots"].append(
            {
                "port": 18643,
                "adminUrl": "http://127.0.0.1:9120",
                "adminTokenFile": "/run/secrets/second-hermes-admin",
            }
        )
        self.policy.write_text(json.dumps(policy))
        self.access.write_text(
            json.dumps(
                {
                    "forgejoOrigin": ORIGIN,
                    "operatorTokenFile": "/run/secrets/campo-forgejo/operator",
                    "setupSeedFile": "/run/secrets/campo-forgejo/seed",
                    "hermesPolicyFile": "/etc/paperclip/hermes-profile-policy.json",
                    "stateDirectory": "/var/lib/campo/forgejo-access",
                    "companies": {
                        self.company: {
                            project: {
                                "owner": "fixture-org",
                                "repo": "project",
                                "teams": teams,
                                "roles": {"engineer": "developer", "qa": "reviewer"},
                            }
                        }
                    },
                }
            )
        )
        eventually(
            "automatic Forgejo plugin installation",
            lambda: self.board.expect("/api/plugins?status=ready"),
            lambda rows: sum(row["pluginKey"] == PLUGIN for row in rows) == 1,
        )
        print(
            "Paperclip installed the bundled Forgejo plugin during startup.", flush=True
        )

    def require_setup_denial(self, manager, message, role="engineer"):
        before = self.admin.expect("/api/profiles")["profiles"]
        for endpoint in ("agents", "agent-hires"):
            body = manager.expect(
                f"/api/companies/{self.company}/{endpoint}",
                {
                    "name": "Hire without Forgejo setup",
                    "role": role,
                    "adapterType": "hermes_gateway",
                    "adapterConfig": {"managedProfile": True},
                },
                status=409,
            )
            assert message in body["error"]
        assert self.admin.expect("/api/profiles")["profiles"] == before

    def check_worker(self, worker, uid, own, peer, writes):
        response = json.loads(
            docker("exec", "-u", uid, worker, PYTHON, "-c", CHECK, own, peer, ORIGIN)
        )
        assert response[0] == [200, writes]
        assert response[1][0] in (403, 404)

    def check_retirement(self, agent, profile):
        credential = self.key(profile, ENV_KEY)
        path = f"/api/agents/{agent}"
        docker(*self.compose, "stop", "dashboard")
        self.board.expect(path + "/terminate", {})
        self.forge.headers = {"Authorization": "token " + credential}
        eventually(
            "revoked Forgejo token",
            lambda: self.forge.call(REPO),
            lambda r: r[0] == 401,
        )
        assert self.board.expect(path)["lifecycleState"] == "terminating"
        assert self.key(profile, ENV_KEY) == credential
        docker(*self.compose, "start", "dashboard")
        eventually(
            "retired agent",
            lambda: self.board.expect(path),
            lambda row: row["lifecycleState"] == "terminated",
        )
        dashboard = docker(*self.compose, "ps", "-q", "dashboard")
        store = f"/var/lib/hermes-slot/retired/{profile}/profiles/{profile}/.env"
        env = docker("exec", dashboard, "cat", store)
        assert all(not line.startswith(f"{ENV_KEY}=") for line in env.splitlines())
        print(
            "The retired token is rejected and the archived profile has no token.",
            flush=True,
        )

    def run(self):
        self.start()
        project = self.enroll()
        self.install_access(project, self.create_repo())
        manager = self.manager()
        self.require_setup_denial(manager, "no approved Forgejo team", role="general")
        operator = self.secrets_dir / "operator"
        operator.chmod(0o644)
        self.require_setup_denial(manager, "must not be accessible")
        operator.chmod(0o600)
        print(
            "Both hire routes refused invalid setup before creating a profile.",
            flush=True,
        )
        first, developer = self.hire(manager, "agents", "engineer")
        _, reviewer = self.hire(manager, "agent-hires", "qa")
        second = docker(*self.compose, "ps", "-q", "second-worker")
        self.check_worker(self.worker, "11001", developer, reviewer, True)
        self.check_worker(second, "11002", reviewer, developer, False)
        print(
            "Both managed hires received usable scoped credentials in separate workers.",
            flush=True,
        )
        previous_credential = self.key(developer, ENV_KEY)
        previous_binding = self.board.expect(f"/api/agents/{first}")["adapterConfig"]
        self.check_retirement(first, developer)
        successor, replacement = self.hire(manager, "agents", "engineer")
        new_binding = self.board.expect(f"/api/agents/{successor}")["adapterConfig"]
        previous_slot = urlparse(previous_binding["apiBaseUrl"]).port
        assert urlparse(new_binding["apiBaseUrl"]).port == previous_slot
        assert self.key(replacement, ENV_KEY) != previous_credential
        self.check_worker(self.worker, "11001", replacement, developer, True)
        print(
            "A different agent received its own credential in the recycled slot.",
            flush=True,
        )
        self.board.expect(f"/api/plugins/{PLUGIN}/disable", {})
        self.require_setup_denial(manager, "bundled Paperclip plugin is not ready")
        print(
            "Both hire routes refused to proceed with the plugin disabled.", flush=True
        )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--paperclip-image", required=True)
    parser.add_argument("--hermes-image", required=True)
    parser.add_argument("--task-bridge", required=True, type=Path)
    parser.set_defaults(recursive=False)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="managed-forgejo-access-") as directory:
        fixture = AccessFixture(Path(directory), args)
        try:
            fixture.run()
        finally:
            docker(*fixture.compose, "down", "-v")


if __name__ == "__main__":
    main()
