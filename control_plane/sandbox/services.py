"""Create the owner accounts and optional Hermes agent in a Campo sandbox."""

import base64
import http.cookiejar
import json
import ssl
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass
from http import HTTPStatus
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

from control_plane.clients.http import NoRedirect
from control_plane.clients.paperclip import (
    SIGN_IN_RATE_LIMIT_MAX_ATTEMPTS,
    sign_in_retry_delay,
)
from control_plane.sandbox import install_time
from control_plane.sandbox.release import ROOT
from control_plane.sandbox.settings import atomic_text, read_private

T = TypeVar("T")
STACK = "campo-sandbox"
CHAT = "chat.campo.localhost"
BOT_NAME = "Campo Agent"
PROJECT_NAME = "Sandbox"
FORGEJO_HEALTH_PATH = "/api/healthz"
GATEWAY_DEFAULTS = ROOT / "components/agent-runtime/hermes/deploy/hermes-gateway.json"


class ApiError(RuntimeError):
    def __init__(
        self, path: str, status: int, *, retry_after: float | None = None
    ) -> None:
        super().__init__(f"{path} returned HTTP {status}")
        self.status = status
        self.retry_after = retry_after


class Api:
    def __init__(
        self, origin: str, cert: Path | None = None, *, timeout: float = 30
    ) -> None:
        self.origin = origin
        self.cert = cert
        # Cold-cache post-restart Paperclip reads can exceed 10s; 30s absorbs startup lag.
        self.timeout = timeout
        self.headers: dict[str, str] = {"Origin": origin}
        self.opener = build_opener(
            ProxyHandler({}),
            NoRedirect(),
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
            with self.opener.open(request, timeout=self.timeout) as response:
                payload = response.read()
                return json.loads(payload) if payload else None
        except HTTPError as error:
            wait_for = (
                sign_in_retry_delay(
                    dict(error.headers.items()) if error.headers else None
                )
                if error.code == HTTPStatus.TOO_MANY_REQUESTS
                else None
            )
            raise ApiError(
                path.split("?")[0], error.code, retry_after=wait_for
            ) from None

    def object(self, path: str) -> dict[str, Any]:
        result = self.call(path)
        if not isinstance(result, dict):
            raise RuntimeError(f"{path} did not return a JSON object.")
        return result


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


def docker(
    *args: str, data: str | None = None, reason: bool = False, timeout: int = 90
) -> str:
    result = subprocess.run(  # noqa: S603 -- native CLI in the disposable guest
        ["docker", *args],  # noqa: S607 -- prepared tool on the guest PATH
        input=data,
        text=True,
        capture_output=True,
        check=False,
        timeout=timeout,
    )
    if result.returncode:
        # Only callers whose script prints a credential-free reason ask for it.
        last = result.stderr.strip().splitlines()[-1:] if reason else []
        raise RuntimeError(
            f"Sandbox Docker {args[0]} failed with exit {result.returncode}."
            + "".join(f" {line[:3000]}" for line in last)
        )
    return result.stdout


def container(project: str, service: str) -> str:
    output = docker(
        "ps",
        "-q",
        "--filter",
        f"label=com.docker.compose.project={STACK}-{project}",
        "--filter",
        f"label=com.docker.compose.service={service}",
    ).splitlines()
    if len(output) != 1:
        raise RuntimeError(f"Expected one running {project}/{service} container.")
    return output[0]


def sign_in_paperclip(api: Api, email: str, password: str) -> None:
    """Sign in to Paperclip, retrying bounded HTTP 429 bursts from Better Auth."""
    payload = {"email": email, "password": password}
    for attempt in range(SIGN_IN_RATE_LIMIT_MAX_ATTEMPTS):
        try:
            api.call("/api/auth/sign-in/email", payload)
            return
        except ApiError as error:
            if (
                error.status == HTTPStatus.TOO_MANY_REQUESTS
                and attempt + 1 < SIGN_IN_RATE_LIMIT_MAX_ATTEMPTS
            ):
                delay = (
                    sign_in_retry_delay(None)
                    if error.retry_after is None
                    else error.retry_after
                )
                time.sleep(delay)
                continue
            raise


def paperclip_owner(api: Api, email: str, password: str) -> None:
    login = {"email": email, "password": password}
    try:
        sign_in_paperclip(api, email, password)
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


def run_timeout_of(agent: dict[str, Any]) -> int | None:
    """The saved adapter limit; missing legacy limits are not the hire default."""
    value = (agent.get("adapterConfig") or {}).get("timeoutSec")
    return value if type(value) is int and value > 0 else None


def managed_adapter_defaults() -> dict[str, Any]:
    defaults = json.loads(GATEWAY_DEFAULTS.read_text())
    return {
        "sessionKeyStrategy": "run",
        "timeoutSec": defaults["stack_hermes_gateway_timeout_seconds"],
    }


def enroll_agent(
    api: Api, company: str, project: str, directory: Path, gateway_key: str
) -> tuple[str, str]:
    route = f"/api/companies/{company}"
    key_name = "campo-gateway"
    saved_key = find_or_create(
        api, route + "/secrets", key_name, {"key": key_name, "value": gateway_key}
    )
    defaults = json.loads(GATEWAY_DEFAULTS.read_text())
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
                "timeoutSec": defaults["stack_hermes_gateway_timeout_seconds"],
                "apiKey": {
                    "type": "secret_ref",
                    "secretId": saved_key["id"],
                    "version": "latest",
                },
            },
            "metadata": {"campoIdentity": "lead", "campoRole": "lead"},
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
    bridge_key = read_private(key_file)
    if bridge_key is None:
        # Retrying after an interrupted write issues a new key without revoking
        # the earlier server-side key; operators rotate orphaned keys if needed.
        key = api.call(
            f"/api/agents/{agent['id']}/keys",
            {
                "name": "Sandbox project reporting",
                "scope": {"kind": "task_bridge", "projectId": project},
            },
        )
        bridge_key = str(key["token"])
        atomic_text(key_file, bridge_key)
    return agent["id"], bridge_key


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
    return {"email": bot["username"], "api_key": bot["api_key"]}


def stage_zulip_trust(directory: Path) -> None:
    certificate = directory / "zulip.crt"
    if not certificate.is_file():
        return
    bundle = directory / "zulip-trust.pem"
    public = Path("/etc/ssl/certs/ca-certificates.crt").read_bytes()
    bundle.write_bytes(public + b"\n" + certificate.read_bytes())
    bundle.chmod(0o644)


def forgejo_owner(api: Api, email: str, password: str) -> None:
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
class Agent:
    paperclip: Api
    company: str
    agent: str
    bridge_key: str
    bot: dict[str, Any]
    lead_key: str | None = None


def owner_setup(
    origins: dict[str, str],
    directory: Path,
    email: str,
    token: Callable[[str], str],
    *,
    with_agent: bool,
) -> Agent | None:
    # Only called from install.apply_stack() after Compose --wait, never on recovery.
    paperclip = Api(origins["paperclip"])
    paperclip_owner(paperclip, email, token("paperclip-password"))
    company = find_or_create(paperclip, "/api/companies", "Campo Sandbox", {})["id"]
    cert = directory / "zulip.crt"
    cert.write_text(
        docker(
            "exec",
            container("zulip", "zulip"),
            "cat",
            "/etc/ssl/certs/zulip.combined-chain.crt",
        )
    )
    zulip = Api(origins["zulip"], cert)
    if with_agent:
        stage_zulip_trust(directory)
    zulip_owner(zulip, email, token("zulip-password"))
    forgejo_owner(Api(origins["forgejo"]), email, token("forgejo-password"))
    atomic_text(
        directory / "credentials.txt",
        "".join(
            f"{label}: {user} / {token(key)}\n"
            for label, user, key in (
                ("Paperclip", email, "paperclip-password"),
                ("Zulip", email, "zulip-password"),
                ("Forgejo", "owner", "forgejo-password"),
            )
        ),
    )
    if not with_agent:
        return None
    if (directory / "team" / "forgejo-agent-access.json").is_file():
        wait_for_forgejo_plugin(paperclip)
    return setup_agent(paperclip, zulip, company, directory, token("gateway-key"))


def wait_for_forgejo_plugin(paperclip: Api) -> None:
    # HTTP health can pass while Paperclip is still installing its bundled plugins.
    wait(
        "the Paperclip Forgejo access plugin",
        lambda: paperclip.call("/api/plugins?status=ready"),
        lambda rows: any(
            row.get("pluginKey") == "campo.forgejo-agent-access" for row in rows
        ),
        timeout=install_time.current().plugin,
    )


def setup_agent(
    paperclip: Api,
    zulip: Api,
    company: str,
    directory: Path,
    gateway_key: str,
) -> Agent:
    project = find_or_create(
        paperclip, f"/api/companies/{company}/projects", PROJECT_NAME, {}
    )["id"]
    agent, bridge = enroll_agent(paperclip, company, project, directory, gateway_key)
    bot = zulip_bot(zulip)
    bot_view = Api(zulip.origin, directory / "zulip.crt")
    bot_view.authenticate(bot["email"], bot["api_key"])
    owner_id = zulip.call("/api/v1/users/me")["user_id"]
    # Zulip can mask an owner's login address in bot-visible events.
    bot["owner_email"] = bot_view.call(f"/api/v1/users/{owner_id}")["user"]["email"]
    key_file = directory / "paperclip-lead-key"
    lead_key = read_private(key_file)
    if (directory / "team").is_dir() and lead_key is None:
        paperclip.call(
            f"/api/companies/{company}",
            {
                "requireBoardApprovalForNewAgents": False,
                "reportingLineHiringPolicy": {"enabled": True},
            },
            method="PATCH",
        )
        paperclip.call(
            f"/api/projects/{project}", {"leadAgentId": agent}, method="PATCH"
        )
        paperclip.call(
            f"/api/agents/{agent}/permissions",
            {"canCreateAgents": True, "canAssignTasks": True},
            method="PATCH",
        )
        # Retrying after an interrupted write issues a new key without revoking
        # the earlier server-side key; operators rotate orphaned keys if needed.
        issued = paperclip.call(f"/api/agents/{agent}/keys", {"name": "Sandbox lead"})
        lead_key = str(issued["token"])
        atomic_text(key_file, lead_key + "\n")
    return Agent(paperclip, company, agent, bridge, bot, lead_key)


def activate_agent(setup: Agent) -> None:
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
