"""Exercise preflight and the script sent to the worker with disposable credentials."""

import io
import json
import os
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from types import SimpleNamespace
from typing import cast
from urllib.parse import urlsplit

import pytest

from control_plane.sandbox import (
    doctor_tools,
    lifecycle,
    settings,
    staffing,
    tool_preflight,
    tool_probe,
)
from control_plane.sandbox.instance import Sandbox

KEY = "fixture-grant"
POLICY = {"fail_closed_budget_enforcement": True}
INFO = {
    "models": ["model-pin"],
    "max_budget": 10,
    "max_parallel_requests": 2,
    "team_id": "project",
}
TEAM = {"team_id": "project", "max_budget": 20}


@pytest.fixture
def gateway():
    seen = []
    defaults = {
        "/health/readiness": (200, {"status": "healthy", "litellm_version": "1.113.1"}),
        "/key/info": (200, {"info": INFO}),
        "/team/info": (200, {"team_info": TEAM}),
        "/v1/models": (200, {"data": [{"id": "model-pin"}]}),
        "/decision/health": (204, {}),
    }

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_GET(self):
            path = urlsplit(self.path).path
            auth = self.headers.get("Authorization")
            seen.append((self.command, path, auth))
            if path != "/health/readiness" and auth != f"Bearer {KEY}":
                self.send_response(401)
                self.end_headers()
                return
            status, body = defaults[path]
            self.send_response(status)
            if status == 302:
                self.send_header("Location", "/v1/models")
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(json.dumps(body).encode())

        do_HEAD = do_GET

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        try:
            yield server.server_port, defaults, seen
        finally:
            server.shutdown()
            thread.join()


@pytest.fixture
def config(tmp_path, monkeypatch, gateway):
    port, _, _ = gateway
    keyfile = tmp_path / "grant"
    keyfile.write_text(KEY)
    keyfile.chmod(0o600)
    monkeypatch.setattr(
        settings,
        "host_settings",
        lambda: {"connections": {"local": {"port": port, **POLICY}}},
    )
    return {
        "project_tools": {
            "llm": {
                "kind": "http",
                "api": "openai",
                "models": ["model-pin"],
                "connection": "local",
                "grants": {"lead": str(keyfile)},
                "expect": {"max_budget_usd": 10, "max_parallel_requests": 2},
            }
        }
    }


def test_preflight_validates_every_grant(config, gateway, tmp_path):
    _, _, seen = gateway
    key = tmp_path / "second"
    key.write_text("other-key")
    key.chmod(0o600)
    config["project_tools"]["llm"]["grants"]["engineer"] = str(key)
    with pytest.raises(tool_probe.ProbeError, match=r"llm/engineer.*HTTP 401") as exc:
        tool_preflight.check(config)
    assert "other-key" not in str(exc.value)
    assert ("GET", "/v1/models", None) in seen


@pytest.mark.parametrize(
    ("version", "policy", "expected"),
    [
        ("1.113.0", POLICY, "Upgrade LiteLLM"),
        ("1.113.1rc1", POLICY, "stable LiteLLM"),
        ("1.113.1", {}, "Enable fail-closed"),
        ("1.113.1", POLICY | {"min_litellm_version": "1.120.0"}, "Upgrade LiteLLM"),
        ("1.113.1", POLICY, None),
        ("1.100.0", POLICY | {"min_litellm_version": "1.99.0"}, None),
    ],
)
def test_version_floor(gateway, version, policy, expected):
    port, responses, _ = gateway
    responses["/health/readiness"] = (
        200,
        {"status": "healthy", "litellm_version": version},
    )
    if expected:
        with pytest.raises(tool_probe.ProbeError, match=expected):
            tool_probe.readiness(f"http://127.0.0.1:{port}", KEY, policy)
    else:
        tool_probe.readiness(f"http://127.0.0.1:{port}", KEY, policy)


def test_detailed_readiness_refuses_unsafe_live_config(gateway):
    port, responses, _ = gateway
    responses["/health/readiness"] = 200, {"status": "healthy"}
    responses["/health/readiness/details"] = (
        200,
        {
            "status": "healthy",
            "litellm_version": "1.113.1",
            "fail_closed_budget_enforcement": False,
        },
    )
    with pytest.raises(tool_probe.ProbeError, match="Enable fail-closed"):
        tool_probe.readiness(f"http://127.0.0.1:{port}", KEY, POLICY)


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        ({"max_budget": None}, "positive key budget"),
        ({"max_budget": 11}, "positive key budget"),
        ({"max_parallel_requests": 3}, "concurrency limit"),
        ({"blocked": True}, "active virtual key"),
        ({"expires": "2000-01-01T00:00:00Z"}, "expired"),
        ({"models": ["other"]}, "allowlist"),
        ({"team_id": None}, "project team"),
    ],
)
def test_key_info_rejects_bad_limits(config, gateway, change, expected):
    _, responses, _ = gateway
    responses["/key/info"] = 200, {"info": INFO | change}
    with pytest.raises(tool_probe.ProbeError, match=expected):
        tool_preflight.check(config)


def test_preflight_rejects_unbudgeted_team_and_ignores_response_body(config, gateway):
    _, responses, _ = gateway
    responses["/team/info"] = 200, {"team_info": TEAM | {"max_budget": float("inf")}}
    with pytest.raises(tool_probe.ProbeError, match="positive budget"):
        tool_preflight.check(config)
    responses["/key/info"] = 401, {"error": KEY}
    with pytest.raises(tool_probe.ProbeError, match="HTTP 401") as exc:
        tool_preflight.check(config)
    assert KEY not in str(exc.value)


def test_apply_stops_before_touching_vm_for_missing_key(config, monkeypatch):
    cfg = config["project_tools"]["llm"]["grants"]
    Path(cfg["lead"]).unlink()
    monkeypatch.setattr(lifecycle, "sandbox_settings", lambda *_: config)
    # No VM API methods exist on this stub. None may run on preflight failure.
    lab = cast(Sandbox, SimpleNamespace(state=Path("sandbox.json"), name="campo-test"))
    with pytest.raises(RuntimeError, match="private key file"):
        lifecycle.apply(lab, Path("sandbox.yml"))


def test_passthrough_uses_declared_zero_cost_head_and_refuses_redirects(
    config, gateway
):
    _, responses, seen = gateway
    tool = config["project_tools"]["llm"]
    tool.update(
        api="passthrough",
        path="/decision",
        check={"method": "HEAD", "path": "/decision/health"},
    )
    assert tool_preflight.check(config)["hosted_tools"]
    assert seen[-2:] == [
        ("HEAD", "/decision/health", f"Bearer {KEY}"),
        ("HEAD", "/decision/health", None),
    ]
    seen.clear()
    responses["/decision/health"] = 302, {}
    with pytest.raises(tool_probe.ProbeError, match="HTTP 302"):
        tool_preflight.check(config)
    assert all(path != "/v1/models" for _, path, _ in seen)


def run_worker(monkeypatch, tmp_path, capsys, payload, env):
    # Exercise the exact script handed to Docker; substitute only its runtime bindings.
    dotenv = SimpleNamespace(
        dotenv_values=lambda stream, **_: dict(
            line.strip().split("=", 1) for line in stream
        )
    )
    monkeypatch.setitem(sys.modules, "dotenv", dotenv)
    monkeypatch.setattr(sys, "argv", ["-c", str(tmp_path)])
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(payload)))
    monkeypatch.setattr(os, "getuid", lambda: 21001)
    (tmp_path / ".env").write_text(
        "".join(f"{name}={value}\n" for name, value in env.items())
    )
    source = Path(tool_probe.__file__).read_text() + doctor_tools.WORKER
    exec(source, {})  # noqa: S102 -- exercise checked-in worker code
    return json.loads(capsys.readouterr().out)


def test_worker_positive_and_negative(monkeypatch, config, gateway, tmp_path, capsys):
    port, _, seen = gateway
    tools = tool_preflight.check(config)["hosted_tools"]
    tools["llm"]["url"] = url = f"http://127.0.0.1:{port}/v1"
    positive = doctor_tools.payload(tools, {"metadata": {staffing.IDENTITY: "lead"}})
    negative = doctor_tools.payload(tools, {})
    env = {
        "CAMPO_TOOL_LLM_URL": url,
        "CAMPO_TOOL_LLM_KEY": KEY,
        "CAMPO_WORKLOAD_BASE_URL": url,
        "CAMPO_WORKLOAD_API_KEY": KEY,
    }
    seen.clear()
    assert KEY not in json.dumps(positive)
    assert KEY not in json.dumps(negative)
    assert run_worker(monkeypatch, tmp_path, capsys, positive, env) == []
    assert seen[-1] == ("GET", "/v1/models", f"Bearer {KEY}")
    assert run_worker(monkeypatch, tmp_path, capsys, negative, {}) == []
    assert seen[-1] == ("GET", "/v1/models", None)
    seen.clear()
    assert "not granted" in run_worker(monkeypatch, tmp_path, capsys, negative, env)[0]
    assert "missing" in run_worker(monkeypatch, tmp_path, capsys, positive, {})[0]
    assert seen == []


def test_worker_negative_rejects_public_route(monkeypatch):
    monkeypatch.setattr(tool_probe, "request", lambda *a, **k: (200, {}))
    with pytest.raises(tool_probe.ProbeError, match="Expected access to be denied"):
        tool_probe.endpoint("http://127.0.0.1", {"api": "openai"}, None)


def test_doctor_exec_sets_worker_uid_and_no_secrets_in_arguments(monkeypatch):
    def docker(*args, **kwargs):
        assert args[:5] == ("exec", "-i", "--user", "21001", "slot")
        assert args[-1] == "/opt/data/profiles/paperclip-worker"
        assert KEY not in json.dumps([args, kwargs])
        return "[]"

    monkeypatch.setattr(doctor_tools, "docker", docker)
    assert doctor_tools.probe_worker("slot", "21001", "paperclip-worker", {}) == []
