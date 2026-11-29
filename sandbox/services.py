"""Seed and exercise the native APIs of the disposable Campo services."""

import base64
import http.cookiejar
import json
import ssl
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TypeVar
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import (
    HTTPCookieProcessor,
    HTTPSHandler,
    ProxyHandler,
    Request,
    build_opener,
)

T = TypeVar("T")
BOT_NAME = "Campo Agent"
PROJECT_NAME = "Sandbox"
REPORT = "I completed the sample task and reported the result from Hermes."
GREETING = "Campo sandbox received your message."
SAMPLE_TASK = "Try a Campo task"


class ApiError(RuntimeError):
    def __init__(self, path: str, status: int) -> None:
        super().__init__(f"{path} returned HTTP {status}")
        self.status = status


class Api:
    def __init__(self, origin: str, cert: Path | None = None) -> None:
        self.origin = origin
        self.headers: dict[str, str] = {"Origin": origin}
        self.opener = build_opener(
            ProxyHandler({}),
            HTTPCookieProcessor(http.cookiejar.CookieJar()),
            HTTPSHandler(context=ssl.create_default_context(cafile=cert)),
        )

    def authenticate(self, user: str, token: str) -> None:
        basic = base64.b64encode(f"{user}:{token}".encode()).decode()
        self.headers["Authorization"] = f"Basic {basic}"

    def call(
        self,
        path: str,
        body: dict[str, Any] | None = None,
        *,
        method: str | None = None,
        form: bool = False,
    ) -> Any:
        data = (
            None
            if body is None
            else (urlencode(body) if form else json.dumps(body)).encode()
        )
        content_type = (
            "application/x-www-form-urlencoded" if form else "application/json"
        )
        request = Request(  # noqa: S310 -- origin is bound to the isolated VM's loopback
            self.origin + path,
            data=data,
            headers={"Content-Type": content_type, **self.headers},
            method=method,
        )
        try:
            with self.opener.open(request, timeout=10) as response:
                payload = response.read()
                return json.loads(payload) if payload else None
        except HTTPError as error:
            raise ApiError(path.split("?")[0], error.code) from None


def wait(
    label: str, read: Callable[[], T], ready: Callable[[T], bool], timeout: int = 180
) -> T:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            result = read()
            if ready(result):
                return result
        except (URLError, ConnectionError, TimeoutError, ssl.SSLEOFError):
            pass
        except ApiError as error:
            if error.status not in (502, 503, 504):
                raise
        time.sleep(2)
    raise RuntimeError(f"Timed out waiting for {label}.")


def wait_for_http(api: Api, path: str) -> None:
    wait(path, lambda: api.call(path), bool)


def docker(*args: str, data: str | None = None) -> str:
    result = subprocess.run(  # noqa: S603 -- native CLI in the disposable guest
        ["docker", *args],  # noqa: S607 -- prepared tool on the guest PATH
        input=data,
        text=True,
        capture_output=True,
        check=False,
        timeout=90,
    )
    if result.returncode:
        raise RuntimeError(
            f"Sandbox Docker {args[0]} failed with exit {result.returncode}."
        )
    return result.stdout


def container(project: str, service: str) -> str:
    output = docker(
        "ps",
        "-q",
        "--filter",
        f"label=com.docker.compose.project=campo-demo-{project}",
        "--filter",
        f"label=com.docker.compose.service={service}",
    ).splitlines()
    if len(output) != 1:
        raise RuntimeError(f"Expected one running {project}/{service} container.")
    return output[0]


def paperclip_owner(api: Api, email: str, password: str) -> None:
    login = {"email": email, "password": password}
    try:
        api.call("/api/auth/sign-in/email", login)
    except ApiError as error:
        if error.status not in (400, 401):
            raise
        api.call("/api/auth/sign-up/email", dict(login, name="Campo Owner"))
    try:
        api.call("/api/bootstrap/claim", {})
    except ApiError as error:
        if error.status != 409:
            raise


def find_or_create(
    api: Api,
    route: str,
    name: str,
    fields: dict[str, Any],
) -> dict[str, Any]:
    rows: list[dict[str, Any]] = api.call(route)
    match = next((row for row in rows if row["name"] == name), None)
    if match is not None:
        return match
    result: dict[str, Any] = api.call(route, dict(fields, name=name))
    return result


def enroll_agent(
    api: Api, company: str, project: str, directory: Path, gateway_key: str
) -> tuple[str, str]:
    route = f"/api/companies/{company}"
    key_name = "campo-demo-gateway"
    saved_key = find_or_create(
        api, route + "/secrets", key_name, {"key": key_name, "value": gateway_key}
    )
    agent = find_or_create(
        api,
        route + "/agents",
        BOT_NAME,
        {
            "role": "general",
            "adapterType": "hermes_gateway",
            "adapterConfig": {
                "apiBaseUrl": "https://campo-hermes:8443",
                "sessionKeyStrategy": "run",
                "apiKey": {
                    "type": "secret_ref",
                    "secretId": saved_key["id"],
                    "version": "latest",
                },
            },
            "runtimeConfig": {
                "heartbeat": {
                    "enabled": True,
                    "intervalSec": 0,
                    "wakeOnAssignment": True,
                }
            },
        },
    )
    key_file = directory / "paperclip-reporting-key"
    if not key_file.exists():
        key = api.call(
            f"/api/agents/{agent['id']}/keys",
            {
                "name": "Campo sample task",
                "scope": {"kind": "task_bridge", "projectId": project},
            },
        )
        key_file.write_text(key["token"])
    return agent["id"], key_file.read_text()


def zulip_owner(api: Api, email: str, password: str) -> None:
    login = {"username": email, "password": password}
    try:
        result = api.call("/api/v1/fetch_api_key", login, form=True)
    except ApiError as error:
        if error.status not in (400, 401, 403, 404):
            raise
        zulip = container("zulip", "zulip")
        invocation = [
            "/home/zulip/deployments/current/manage.py",
            "create_realm",
            "Campo Sandbox",
            email,
            "Campo Owner",
            "--password-file=/dev/stdin",
        ]
        docker("exec", "-i", "-u", "zulip", zulip, *invocation, data=password + "\n")
        result = api.call("/api/v1/fetch_api_key", login, form=True)
    api.authenticate(email, result["api_key"])


def zulip_bot(api: Api) -> dict[str, Any]:
    bots: list[dict[str, Any]] = api.call("/api/v1/bots")["bots"]
    if not any(bot["full_name"] == BOT_NAME for bot in bots):
        api.call(
            "/api/v1/bots",
            {"full_name": BOT_NAME, "short_name": "campo", "bot_type": "1"},
            form=True,
        )
        bots = api.call("/api/v1/bots")["bots"]
    bot = next(row for row in bots if row["full_name"] == BOT_NAME)
    users: list[dict[str, Any]] = api.call("/api/v1/users")["members"]
    email = bot["username"]
    user_id = next(row["user_id"] for row in users if row["email"] == email)
    return {"email": email, "api_key": bot["api_key"], "user_id": user_id}


def forgejo_owner(api: Api, email: str, password: str) -> None:
    wait_for_http(api, "/api/v1/version")
    api.authenticate("owner", password)
    try:
        api.call("/api/v1/user")
    except ApiError as error:
        if error.status != 401:
            raise
        docker(
            "exec",
            container("forgejo", "forgejo"),
            "forgejo",
            "admin",
            "user",
            "create",
            "--username",
            "owner",
            "--email",
            email,
            "--password",
            password,
            "--admin",
            "--must-change-password=false",
        )
        api.call("/api/v1/user")


@dataclass
class Setup:
    paperclip: Api
    zulip: Api
    company: str
    project: str
    agent: str
    bridge_key: str
    bot: dict[str, Any]


def owner_setup(
    ports: dict[str, int],
    directory: Path,
    email: str,
    token: Callable[[str], str],
    chat_host: str,
) -> Setup:
    paperclip = Api(f"http://127.0.0.1:{ports['paperclip']}")
    wait_for_http(paperclip, "/api/health")
    paperclip_owner(paperclip, email, token("paperclip-password"))
    company = find_or_create(
        paperclip,
        "/api/companies",
        "Campo Sandbox",
        {"requireBoardApprovalForNewAgents": False},
    )["id"]
    project = find_or_create(
        paperclip, f"/api/companies/{company}/projects", PROJECT_NAME, {}
    )["id"]
    agent, bridge = enroll_agent(
        paperclip, company, project, directory, token("gateway-key")
    )
    cert = directory / "zulip.crt"
    cert.write_text(
        docker(
            "exec",
            container("zulip", "zulip"),
            "cat",
            "/etc/ssl/certs/zulip.combined-chain.crt",
        )
    )
    zulip = Api(f"https://{chat_host}:{ports['zulip']}", cert)
    zulip_owner(zulip, email, token("zulip-password"))
    bot = zulip_bot(zulip)
    bot_view = Api(zulip.origin, cert)
    bot_view.authenticate(bot["email"], bot["api_key"])
    owner_id = zulip.call("/api/v1/users/me")["user_id"]
    # Zulip can mask an owner's login address in bot-visible events.
    bot["owner_email"] = bot_view.call(f"/api/v1/users/{owner_id}")["user"]["email"]
    forgejo_owner(
        Api(f"http://127.0.0.1:{ports['forgejo']}"), email, token("forgejo-password")
    )
    (directory / "credentials.txt").write_text(
        "".join(
            f"{label}: {user} / {token(key)}\n"
            for label, user, key in (
                ("Paperclip", email, "paperclip-password"),
                ("Zulip", email, "zulip-password"),
                ("Forgejo", "owner", "forgejo-password"),
            )
        )
    )
    return Setup(paperclip, zulip, company, project, agent, bridge, bot)


def activate_agent(setup: Setup) -> None:
    api = setup.paperclip
    path = f"/api/agents/{setup.agent}"
    agent = api.call(path)
    checks = f"/api/companies/{setup.company}/adapters/hermes_gateway/test-environment"
    wait(
        "Paperclip's Hermes connection check",
        lambda: api.call(
            checks, {"agentId": setup.agent, "adapterConfig": agent["adapterConfig"]}
        ),
        lambda result: result["status"] == "pass",
    )
    # Paperclip may have checked the agent before the gateway started.
    agent = wait(
        "initial Paperclip agent verification",
        lambda: api.call(path),
        lambda row: row["lifecycleState"] == "ready" or bool(row.get("lifecycleError")),
    )
    if agent.get("lifecycleError"):
        api.call(path + "/lifecycle/retry", {})
    wait(
        "Paperclip agent ready",
        lambda: api.call(path),
        lambda row: row["lifecycleState"] == "ready",
    )


def task_proof(setup: Setup) -> dict[str, str]:
    api = setup.paperclip
    activate_agent(setup)
    route = f"/api/companies/{setup.company}/issues"
    issues: list[dict[str, Any]] = api.call(route)
    issue = next((row for row in issues if row["title"] == SAMPLE_TASK), None)
    if issue is None:
        issue = api.call(
            route,
            {
                "title": SAMPLE_TASK,
                "projectId": setup.project,
                "status": "backlog",
            },
        )
    path = f"/api/issues/{issue['id']}"
    if issue["status"] == "backlog":
        api.call(
            path,
            {
                "description": f"Campo task {issue['identifier']}. Open this issue and use the reporting tool to mark it done.",
                "assigneeAgentId": setup.agent,
                "status": "todo",
            },
            method="PATCH",
        )
    wait(
        "Hermes task completion",
        lambda: api.call(path),
        lambda row: row["status"] == "done",
    )
    comment = next(
        row
        for row in api.call(path + "/comments")
        if row["authorAgentId"] == setup.agent and row["body"] == REPORT
    )
    run_id = comment["createdByRunId"]
    run = api.call(f"/api/heartbeat-runs/{run_id}")
    if run["agentId"] != setup.agent or run["issueId"] != issue["id"]:
        raise RuntimeError(
            "Paperclip did not attribute the report to this agent's task run."
        )
    return {
        "task": issue["identifier"],
        "status": "done",
        "comment": comment["id"],
        "run": run_id,
    }


def chat_proof(setup: Setup) -> dict[str, int]:
    api = setup.zulip
    # Keep the example in its own topic and exercise the real inbound adapter.
    topic = "Sandbox " + str(time.time_ns())
    stream = "Campo"
    api.call(
        "/api/v1/users/me/subscriptions",
        {
            "subscriptions": json.dumps([{"name": stream}]),
            "principals": json.dumps(
                [api.call("/api/v1/users/me")["user_id"], setup.bot["user_id"]]
            ),
            "announce": "false",
        },
        form=True,
    )
    message = api.call(
        "/api/v1/messages",
        {
            "type": "stream",
            "to": stream,
            "topic": topic,
            "content": f"@**{BOT_NAME}** Campo sandbox hello",
        },
        form=True,
    )
    query = urlencode(
        {
            "anchor": "newest",
            "num_before": 20,
            "num_after": 0,
            "narrow": json.dumps(
                [
                    {"operator": "stream", "operand": stream},
                    {"operator": "topic", "operand": topic},
                ]
            ),
        }
    )

    def reply() -> int:
        messages = api.call("/api/v1/messages?" + query)["messages"]
        return next(
            (
                row["id"]
                for row in messages
                if row["id"] > message["id"]
                and row["sender_id"] == setup.bot["user_id"]
                and GREETING in row["content"]
            ),
            0,
        )

    return {
        "mention": message["id"],
        "reply": wait("native Hermes Zulip reply", reply, bool),
    }


def proof(setup: Setup) -> dict[str, Any]:
    return {
        "paperclip": task_proof(setup),
        "zulip": chat_proof(setup),
        "forgejo": "owner authenticated",
    }
