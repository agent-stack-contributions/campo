"""Run isolated native Paperclip/Hermes qualification using disposable Docker resources."""

import argparse
import hashlib
import json
import secrets
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
RECIPE = HERE.parents[1] / "examples" / "native-hermes-hire"
PYTHON = "/opt/hermes/.venv/bin/python"


def docker(*args, input_data=None):
    executable = shutil.which("docker")
    if executable is None:
        raise RuntimeError("Docker is required for the disposable fixture")
    result = subprocess.run(  # noqa: S603 -- call Docker with fixture arguments and no shell
        [executable, *args],
        input=input_data,
        text=True,
        capture_output=True,
        timeout=180,
    )
    if result.returncode:
        raise RuntimeError(f"Docker {args[0]} failed: {result.stderr.strip()}")
    return result.stdout.strip()


def eventually(label, read, condition=bool, timeout=90):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            observed = read()
            if condition(observed):
                return observed
        except ConnectionError:
            pass
        time.sleep(0.75)
    raise AssertionError(f"Timed out waiting for {label}")


class Http:
    def __init__(
        self, container: str, port: int, headers: dict[str, str] | None = None
    ) -> None:
        self.container = container
        self.base = f"http://127.0.0.1:{port}"
        self.headers = headers or {}
        self.cookies: dict[str, str] = {}

    def call(self, path, body=None, method=None, headers=None):
        request = {
            "url": self.base + path,
            "body": None if body is None else json.dumps(body),
            "method": method or ("GET" if body is None else "POST"),
            "headers": {
                "Content-Type": "application/json",
                "Cookie": "; ".join(self.cookies.values()),
                **self.headers,
                **(headers or {}),
            },
        }
        output = docker(
            "exec",
            "-i",
            self.container,
            "node",
            "-e",
            """
            const {url, ...options} = JSON.parse(require('fs').readFileSync(0, 'utf8'));
            fetch(url, {...options, redirect: 'manual', signal: AbortSignal.timeout(8000)})
              .then(async res => {
                const body = await res.text();
                let parsed = null;
                try { parsed = JSON.parse(body); } catch {}
                console.log(JSON.stringify([res.status, parsed, res.headers.getSetCookie()]));
              }).catch(() => console.log('null'));
        """,
            input_data=json.dumps(request),
        )
        result = json.loads(output)
        if result is None:
            raise ConnectionError(f"Fixture listener is unavailable on {self.base}")
        status, payload, cookies = result
        for cookie in cookies:
            pair = cookie.split(";", 1)[0]
            self.cookies[pair.split("=", 1)[0]] = pair
        return status, payload

    def expect(self, path, body=None, method=None, status=200):
        code, payload = self.call(path, body, method)
        if code != status:
            error = payload.get("error") if isinstance(payload, dict) else None
            if isinstance(error, str) and len(error) < 200:
                raise AssertionError(
                    f"{method or ('POST' if body is not None else 'GET')} {path}: {code}: {error}"
                )
            raise AssertionError(
                f"{method or ('POST' if body is not None else 'GET')} {path}: expected {status}, got {code}"
            )
        return payload


class Fixture:
    def __init__(self, root: Path, args: argparse.Namespace) -> None:
        name = f"recipe-hire-{secrets.token_hex(4)}"
        self.policy = root / "policy.json"
        self.policy.write_text("{}")
        token = root / "admin-token"
        token.write_text(secrets.token_hex(32))
        token.chmod(0o444)
        env = root / "fixture.env"
        password = secrets.token_hex(24)
        env.write_text(
            "\n".join(
                (
                    f"POSTGRES_PASSWORD={password}",
                    f"PAPERCLIP_DATABASE_URL=postgresql://paperclip:{password}@db:5432/paperclip",
                    f"BETTER_AUTH_SECRET={secrets.token_hex(32)}",
                    f"PAPERCLIP_PROFILE_IMAGE={args.paperclip_image}",
                    f"HERMES_PROFILE_IMAGE={args.hermes_image}",
                    "HERMES_PROFILE_UID=11001",
                    "HERMES_PROFILE_GID=11001",
                    "HERMES_PROFILE_GATEWAY_PORT=18642",
                    f"HERMES_PROFILE_POLICY_FILE={self.policy}",
                    f"HERMES_ADMIN_TOKEN_FILE={token}",
                    f"PAPERCLIP_HERMES_ADMIN_TOKEN_FILE={token}",
                    f"PAPERCLIP_TASK_BRIDGE_DIR={args.task_bridge.resolve().parent}",
                )
            )
            + "\n"
        )
        override = root / "fixture.yml"
        override.write_text(f"""
services:
  server:
    ports: !reset []
    environment:
      PAPERCLIP_TELEMETRY_DISABLED: "1"
      PAPERCLIP_DB_MIGRATE: "1"
      SERVE_UI: "false"
  model:
    image: {args.hermes_image}
    entrypoint: [{PYTHON}, /fixture-model.py]
    network_mode: service:server
    volumes:
      - {json.dumps(str(HERE / "model.py") + ":/fixture-model.py:ro")}
networks:
  default:
    internal: true
""")
        self.compose: tuple[str, ...] = (
            "compose",
            "--env-file",
            str(env),
            "-p",
            name,
            "-f",
            str(RECIPE / "compose.yml"),
            "-f",
            str(override),
        )

    def start(self) -> None:
        docker(*self.compose, "config", "--quiet")
        docker(*self.compose, "up", "-d", "--pull", "never")
        server = docker(*self.compose, "ps", "-q", "server")
        self.worker = docker(*self.compose, "ps", "-q", "hermes")
        self.board = Http(server, 3100, {"Origin": "http://127.0.0.1:3100"})
        token = self.policy.with_name("admin-token").read_text()
        self.admin = Http(server, 9119, {"X-Hermes-Session-Token": token})
        self.gateway = Http(server, 18642)
        eventually(
            "Paperclip", lambda: self.board.call("/api/health"), lambda r: r[0] == 200
        )
        eventually(
            "Dashboard", lambda: self.admin.call("/api/profiles"), lambda r: r[0] == 200
        )

    def enroll(self) -> str:
        self.board.expect(
            "/api/auth/sign-up/email",
            {
                "name": "Fixture operator",
                "email": "native-hire@example.test",
                "password": secrets.token_hex(24),
            },
        )
        self.board.expect("/api/bootstrap/claim", {})
        self.company = self.board.expect(
            "/api/companies",
            {
                "name": "Native hire",
                "requireBoardApprovalForNewAgents": False,
            },
            status=201,
        )["id"]
        project: str = self.board.expect(
            f"/api/companies/{self.company}/projects",
            {"name": "Managed profile"},
            status=201,
        )["id"]
        policy = json.loads((RECIPE / "policy.example.json").read_text())
        policy.update(companyId=self.company, projectId=project)
        policy["profileConfig"]["model"].update(
            default="fixture",
            base_url="http://127.0.0.1:18765/v1",
            api_key="fixture-model-key",
        )
        self.policy.write_text(json.dumps(policy))
        return project

    def hire(
        self, actor: Http, endpoint: str, role: str = "general"
    ) -> tuple[str, str]:
        reply = actor.expect(
            f"/api/companies/{self.company}/{endpoint}",
            {
                "name": f"Managed fixture {endpoint}",
                "role": role,
                "adapterType": "hermes_gateway",
                "adapterConfig": {"managedProfile": True},
                "runtimeConfig": {
                    "heartbeat": {
                        "enabled": True,
                        "intervalSec": 0,
                        "wakeOnAssignment": True,
                    }
                },
            },
            status=201,
        )
        agent = (reply["agent"] if endpoint == "agent-hires" else reply)["id"]
        path = f"/api/agents/{agent}"
        row = eventually(
            "managed agent readiness",
            lambda: self.board.expect(path),
            lambda agent: agent["lifecycleState"] == "ready",
        )
        config = row["adapterConfig"]
        profile: str = config["expectedProfile"]
        assert profile == f"paperclip-{agent}"
        assert config["apiKey"]["type"] == "secret_ref"
        if actor is not self.board:
            manager = actor.expect("/api/agents/me")["id"]
            assert agent != manager
            assert row["reportsTo"] == manager
            assert config["managedProfileAuthorizedBy"] == manager
            assert (
                config["managedProfilePolicyDigest"]
                == hashlib.sha256(self.policy.read_bytes()).hexdigest()
            )
        result = self.board.expect(
            f"/api/companies/{self.company}/adapters/hermes_gateway/test-environment",
            {"agentId": agent, "adapterConfig": config},
        )
        assert result["status"] == "pass"
        assert "hermes_gateway_profile_ready" in {
            check["code"] for check in result["checks"]
        }
        print(
            json.dumps({"lifecycle": "ready", "agent": agent, "profile": profile}),
            flush=True,
        )
        return agent, profile

    def leave_retired_binding(self) -> None:
        """Retain the saved URL of a terminated, manually configured agent."""
        url = self.gateway.base + "/"
        agent = self.board.expect(
            f"/api/companies/{self.company}/agents",
            {
                "name": "Historical Hermes connection",
                "adapterType": "hermes_gateway",
                "adapterConfig": {"apiBaseUrl": url},
                "runtimeConfig": {"heartbeat": {"enabled": False}},
            },
            status=201,
        )["id"]
        path = f"/api/agents/{agent}"
        self.board.expect(path + "/terminate", {})
        historical = eventually(
            "historical agent termination",
            lambda: self.board.expect(path),
            lambda row: row["lifecycleState"] == "terminated",
        )
        assert historical["adapterConfig"]["apiBaseUrl"] == url

    def manager(self) -> Http:
        route = f"/api/companies/{self.company}/agents"
        manager = self.board.expect(
            route,
            {"name": "Fixture manager", "role": "ceo", "adapterType": "process"},
            status=201,
        )["id"]
        stranger = self.board.expect(
            route,
            {"name": "Other branch", "adapterType": "process"},
            status=201,
        )["id"]
        key = self.board.expect(
            f"/api/agents/{manager}/keys",
            {"name": "Fixture manager"},
            status=201,
        )["token"]
        caller = Http(self.board.container, 3100, auth(key))
        admission = {
            "name": "Denied candidate",
            "adapterType": "hermes_gateway",
            "adapterConfig": {"managedProfile": True},
        }
        before = self.admin.expect("/api/profiles")["profiles"]
        routes = [
            f"/api/companies/{self.company}/{endpoint}"
            for endpoint in ("agents", "agent-hires")
        ]
        for path in routes:
            caller.expect(path, admission, status=403)
        policy = json.loads(self.policy.read_text())
        policy["allowReportingLineHires"] = True
        self.policy.write_text(json.dumps(policy))
        for path in routes:
            caller.expect(path, dict(admission, reportsTo=stranger), status=403)
            caller.expect(
                path,
                dict(
                    admission,
                    adapterConfig={
                        "managedProfile": True,
                        "apiBaseUrl": "https://unapproved.example.test",
                        "managedProfileAuthorizedBy": manager,
                    },
                ),
                status=403,
            )
        assert self.admin.expect("/api/profiles")["profiles"] == before
        print(
            "Both hire paths refused unapproved policy, unrelated management and adapter overrides.",
            flush=True,
        )
        return caller

    def report(self, agent: str, project: str, status: str = "done") -> None:
        issue = self.board.expect(
            f"/api/companies/{self.company}/issues",
            {
                "title": f"Fixture {status} assignment for {agent[:8]}",
                "projectId": project,
            },
            status=201,
        )
        path = f"/api/issues/{issue['id']}"
        self.board.expect(
            path,
            {
                "description": f"Fixture issue {issue['identifier']}. Report {status}. Store the memory marker.",
                "assigneeAgentId": agent,
                "status": "todo",
            },
            method="PATCH",
        )
        reported = eventually(
            "reported issue",
            lambda: self.board.expect(path),
            lambda row: row["status"] == status,
        )
        if status == "blocked":
            assert reported["blockedOwnerNotifiedAt"] is None
            assert reported["unblockDescriptor"] == {
                "owner": {"agentId": agent},
                "action": "Retry after the fixture mirror is back online.",
            }
        comment = next(
            c
            for c in self.board.expect(path + "/comments")
            if c["authorAgentId"] == agent and c["body"] == "native-hire-fixture-report"
        )
        run = self.board.expect(f"/api/heartbeat-runs/{comment['createdByRunId']}")
        assert run["agentId"] == agent
        assert run["issueId"] == issue["id"]
        evidence = {"status": status, "issue": issue["id"], "comment": comment["id"]}
        print(json.dumps(evidence | {"run": comment["createdByRunId"]}), flush=True)

    def check_operator_unblock_notification(self, agent: str, project: str) -> None:
        issue = self.board.expect(
            f"/api/companies/{self.company}/issues",
            {"title": f"Fixture operator report for {agent[:8]}", "projectId": project},
            status=201,
        )
        path = f"/api/issues/{issue['id']}"
        report = self.board.expect(
            path,
            {
                "status": "blocked",
                "unblockDescriptor": {
                    "owner": {"agentId": agent},
                    "action": "Check the fixture mirror.",
                },
            },
            method="PATCH",
        )
        assert report["blockedOwnerNotifiedAt"] is not None
        assert (
            self.board.expect(path)["blockedOwnerNotifiedAt"]
            == report["blockedOwnerNotifiedAt"]
        )
        print("Operator report notified the assigned unblock owner.", flush=True)

    def key(self, profile: str, name: str) -> str:
        env = str(
            docker("exec", self.worker, "cat", f"/opt/data/profiles/{profile}/.env")
        )
        return next(
            line.split("=", 1)[1]
            for line in env.splitlines()
            if line.startswith(name + "=")
        )

    def check_isolation(self, profile: str) -> None:
        docker(
            "exec",
            "--user",
            "11001:11001",
            self.worker,
            "sh",
            "-ec",
            'test ! -e /run/secrets/hermes-admin && test -z "${HERMES_DASHBOARD_SESSION_TOKEN+x}"',
        )
        assert Http(self.board.container, 9119).call("/api/profiles")[0] in (401, 403)
        gateway_key = self.key(profile, "API_SERVER_KEY")
        path = f"/p/{profile}/health/detailed"
        assert self.gateway.call(path, headers=auth(gateway_key))[0] == 200
        assert self.gateway.call(path, headers=auth(secrets.token_hex(32)))[0] == 401
        print(
            "Worker has no Dashboard token. Named-profile readiness denies a wrong key.",
            flush=True,
        )

    def retire(self, agent: str, profile: str) -> None:
        agent_path = f"/api/agents/{agent}"
        secret_id = self.board.expect(agent_path)["adapterConfig"]["apiKey"]["secretId"]
        key = self.key(profile, "PAPERCLIP_BRIDGE_API_KEY")
        gateway_key = self.key(profile, "API_SERVER_KEY")
        readiness = f"/p/{profile}/health/detailed"
        eventually(
            "idle gateway",
            lambda: self.gateway.call(readiness, headers=auth(gateway_key)),
            lambda r: r[0] == 200
            and r[1]["active_agents"] == 0
            and r[1]["readiness"]["checks"]["background_queues"]["active_api_runs"]
            == 0,
        )
        self.board.expect(agent_path + "/terminate", {})
        eventually(
            "retirement",
            lambda: self.board.expect(agent_path),
            lambda row: row["lifecycleState"] == "terminated",
        )
        status, gateway = self.admin.call(f"/api/status?profile={profile}")
        assert status == 404 or (status == 200 and not gateway["gateway_running"])
        assert self.board.call(f"/api/secrets/{secret_id}/usage")[0] == 404
        assert (
            Http(self.board.container, 3100, auth(key)).call(
                "/api/agents/me/inbox-lite"
            )[0]
            == 401
        )
        print("Retirement stopped the gateway and revoked both keys.", flush=True)

    def check_retired_memory(self, profile: str) -> None:
        dashboard = docker(*self.compose, "ps", "-q", "dashboard")
        store = f"/var/lib/hermes-slot/retired/{profile}/profiles/{profile}"
        env = docker("exec", dashboard, "cat", f"{store}/.env")
        assert "PAPERCLIP_BRIDGE_API_KEY=" not in env
        assert "API_SERVER_KEY=" not in env
        memory = docker("exec", dashboard, "cat", f"{store}/memories/MEMORY.md")
        assert "native-hire-fixture-memory" in memory
        print(
            "Retired memory is available to the Dashboard with neither runtime key.",
            flush=True,
        )


def auth(key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {key}"}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--paperclip-image", required=True)
    parser.add_argument("--hermes-image", required=True)
    parser.add_argument("--task-bridge", required=True, type=Path)
    parser.add_argument("--delegated", action="store_true")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="native-hire-") as directory:
        root = Path(directory)
        fixture = Fixture(root, args)
        try:
            fixture.start()
            project = fixture.enroll()
            caller = fixture.manager() if args.delegated else fixture.board
            fixture.leave_retired_binding()
            endpoints = (
                ("agents", "agent-hires") if args.delegated else ("agent-hires",)
            )
            for endpoint in endpoints:
                agent, profile = fixture.hire(caller, endpoint)
                fixture.check_isolation(profile)
                fixture.report(agent, project)
                fixture.report(agent, project, "blocked")
                fixture.check_operator_unblock_notification(agent, project)
                fixture.retire(agent, profile)
                fixture.check_retired_memory(profile)
        finally:
            docker(*fixture.compose, "down", "-v")


if __name__ == "__main__":
    main()
