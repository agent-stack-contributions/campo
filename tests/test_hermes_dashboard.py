"""The Hermes Dashboard helper: request shape, refusals and the real node script."""

import json
import re
import shutil
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any, ClassVar

import pytest

from control_plane.sandbox import hermes_dashboard, team
from tests import dashboard_fixture as dashboard

ROOT = Path(__file__).resolve().parents[1]
SLOT = team.slot_entry((11001, 18642, 18643))
node = pytest.mark.skipif(shutil.which("node") is None, reason="node is not on PATH")


def test_request_travels_on_stdin_only(monkeypatch):
    docker = dashboard.install(monkeypatch)
    hermes_dashboard.put_env(SLOT, "paperclip-a1", "PAPERCLIP_API_KEY", "s3cret-value")
    (call,) = docker.call_args_list
    assert call.args[:2] == ("exec", "-i")
    assert call.args[3:5] == ("node", "-e")
    assert call.args[5] == hermes_dashboard.SCRIPT
    assert call.kwargs["reason"] is True
    assert "s3cret-value" not in repr(call.args)
    sent = json.loads(call.kwargs["data"])
    assert sent["slot"] == {
        "adminUrl": SLOT["adminUrl"],
        "adminTokenFile": SLOT["adminTokenFile"],
    }
    assert sent["op"] == "calls"
    assert sent["calls"][0]["body"]["value"] == "s3cret-value"


@pytest.mark.parametrize(
    "path",
    [
        "http://evil.example/api/x",
        "//evil.example/api/x",
        "/etc/passwd",
        "/apix",
        "/api/a b",
        "api/status",
        "",
    ],
)
def test_paths_outside_the_dashboard_api_are_refused(monkeypatch, path):
    docker = dashboard.install(monkeypatch)
    with pytest.raises(ValueError, match="outside /api/"):
        hermes_dashboard.call(SLOT, "p", [{"method": "GET", "path": path}])
    docker.assert_not_called()


def test_unsupported_methods_are_refused(monkeypatch):
    docker = dashboard.install(monkeypatch)
    with pytest.raises(ValueError, match="method"):
        hermes_dashboard.call(SLOT, "p", [{"method": "PATCH", "path": "/api/x"}])
    docker.assert_not_called()


def test_profile_names_are_encoded_into_paths(monkeypatch):
    docker = dashboard.install(monkeypatch)
    hermes_dashboard.put_soul(SLOT, "p/../x?y", "text")
    path = dashboard.requests(docker)[0]["calls"][0]["path"]
    assert path == "/api/profiles/p%2F..%2Fx%3Fy/soul"


def test_slot_container_names_the_worker_from_its_token_file(monkeypatch):
    seen = []

    def container(*args: str) -> str:
        seen.append(args)
        return "c"

    monkeypatch.setattr(hermes_dashboard, "container", container)
    assert hermes_dashboard.slot_container(SLOT) == "c"
    assert seen == [("paperclip", "slot-11001")]
    for name in ("admin-token-11001", "dashboard-", "dashboard-1x", "dashboard-1/2"):
        slot = SLOT | {"adminTokenFile": "/etc/paperclip/secrets/" + name}
        with pytest.raises(RuntimeError, match="unexpected name"):
            hermes_dashboard.slot_container(slot)


def test_unreadable_output_is_an_error(monkeypatch):
    monkeypatch.setattr(hermes_dashboard, "container", lambda *_: "c")
    monkeypatch.setattr(hermes_dashboard, "docker", lambda *a, **k: "not json")
    with pytest.raises(RuntimeError, match="unreadable"):
        hermes_dashboard.put_config(SLOT, "p", {})


def test_no_node_source_remains_in_the_callers():
    for name in ("organization", "managed_models", "approvals", "board_chat"):
        source = (ROOT / f"control_plane/sandbox/{name}.py").read_text()
        assert not re.search(r'"node"|require\("node|fetch\(|X-Hermes-Session', source)
        assert "[10:]" not in source


class Dashboard(BaseHTTPRequestHandler):
    """A stdlib stand-in for the Hermes Dashboard."""

    log: ClassVar[list[dict[str, Any]]] = []
    other: ClassVar[list[str]] = []
    running = True

    def answer(
        self, status: int, body: Any = None, headers: dict[str, str] | None = None
    ) -> None:
        data = json.dumps(body).encode() if body is not None else b""
        self.send_response(status)
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def handle_any(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length)) if length else None
        self.log.append(
            {
                "method": self.command,
                "path": self.path,
                "token": self.headers.get("X-Hermes-Session-Token"),
                "body": body,
            }
        )
        path = self.path.split("?")[0]
        if path == "/api/missing":
            return self.answer(404, {"detail": "secret-body"})
        if path == "/api/broken":
            return self.answer(500, {"detail": "secret-body"})
        if path == "/api/redirect":
            return self.answer(302, None, {"Location": self.other[0]})
        if path == "/api/gateway/stop":
            Dashboard.running = False
            return self.answer(200, {"pid": 7})
        if path == "/api/gateway/start":
            Dashboard.running = True
            return self.answer(200, {"pid": 8})
        if path.startswith("/api/actions/gateway-"):
            pid = 7 if "stop" in path else 8
            return self.answer(200, {"pid": pid, "running": False, "exit_code": 0})
        if path == "/api/gateway/lifecycle":
            return self.answer(200, {"settled": True})
        if path == "/api/status":
            return self.answer(
                200,
                {
                    "gateway_running": Dashboard.running,
                    "gateway_state": "running" if Dashboard.running else "stopped",
                },
            )
        return self.answer(200, {"ok": path})

    do_GET = do_PUT = do_POST = do_DELETE = handle_any

    def log_message(self, *_args: Any) -> None:
        pass


class Other(BaseHTTPRequestHandler):
    hits: ClassVar[list[Any]] = []

    def do_GET(self):
        self.hits.append(self.headers.get("X-Hermes-Session-Token"))
        self.send_response(200)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *_args: Any) -> None:
        pass


@pytest.fixture
def live(tmp_path, monkeypatch):
    """Run the real script with node against a local Dashboard."""
    servers = [HTTPServer(("127.0.0.1", 0), handler) for handler in (Dashboard, Other)]
    for server in servers:
        threading.Thread(target=server.serve_forever, daemon=True).start()
    Dashboard.log, Other.hits, Dashboard.running = [], [], True
    Dashboard.other = [f"http://127.0.0.1:{servers[1].server_port}/api/leak"]
    token = tmp_path / "dashboard-11001"
    token.write_text("the-token\n")
    slot = {
        "adminUrl": f"http://127.0.0.1:{servers[0].server_port}",
        "adminTokenFile": str(token),
    }

    def docker(
        *args: str, data: str | None = None, reason: bool = False, timeout: int = 60
    ) -> str:
        result = subprocess.run(  # noqa: S603
            ["node", "-e", args[-1]],  # noqa: S607
            input=data,
            text=True,
            capture_output=True,
            timeout=timeout,
            check=False,
        )
        if result.returncode:
            raise RuntimeError(result.stderr.strip().splitlines()[-1])
        return result.stdout

    monkeypatch.setattr(hermes_dashboard, "docker", docker)
    monkeypatch.setattr(hermes_dashboard, "container", lambda *_: "c")
    yield slot
    for server in servers:
        server.shutdown()


@node
def test_script_sends_the_token_and_returns_each_response(live):
    results = hermes_dashboard.call(
        live,
        "paperclip-a1",
        [
            {"method": "PUT", "path": "/api/config?profile=x", "body": {"config": {}}},
            {"method": "DELETE", "path": "/api/missing", "allowMissing": True},
            {"method": "GET", "path": "/api/status"},
        ],
    )
    assert results[0] == {"ok": "/api/config"}
    assert results[1] is None
    assert results[2]["gateway_running"] is True
    assert {entry["token"] for entry in Dashboard.log} == {"the-token"}
    assert Dashboard.log[0]["body"] == {"config": {}}


@node
def test_failure_names_the_request_and_never_the_body(live):
    with pytest.raises(RuntimeError) as error:
        hermes_dashboard.call(
            live, "p", [{"method": "PUT", "path": "/api/broken?key=v", "body": {}}]
        )
    assert str(error.value).endswith("PUT /api/broken returned HTTP 500")
    assert "secret-body" not in str(error.value)
    assert "key=v" not in str(error.value)


@node
def test_redirects_are_not_followed(live):
    with pytest.raises(RuntimeError):
        hermes_dashboard.call(live, "p", [{"method": "GET", "path": "/api/redirect"}])
    assert Other.hits == []


@node
@pytest.mark.parametrize(
    "path", ["//127.0.0.1:1/api/x", "http://127.0.0.1:1/api/x", "/other"]
)
def test_script_refuses_paths_the_python_check_would_miss(live, path):
    request = {
        "slot": live,
        "profile": "p",
        "op": "calls",
        "calls": [{"method": "GET", "path": path}],
    }
    result = subprocess.run(  # noqa: S603
        ["node", "-e", hermes_dashboard.SCRIPT],  # noqa: S607
        input=json.dumps(request),
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 1
    assert "Refused Dashboard path" in result.stderr
    assert Dashboard.log == []


@node
def test_gateway_stop_and_start_are_separate_invocations(live):
    hermes_dashboard.gateway_stop(live, "paperclip-a1")
    assert Dashboard.running is False
    assert [e["path"].split("?")[0] for e in Dashboard.log][:2] == [
        "/api/status",
        "/api/gateway/stop",
    ]
    Dashboard.log.clear()
    hermes_dashboard.gateway_start(live, "paperclip-a1")
    assert Dashboard.running is True
    assert Dashboard.log[0]["path"].split("?")[0] == "/api/gateway/start"
    assert "/api/gateway/lifecycle" in {e["path"].split("?")[0] for e in Dashboard.log}
