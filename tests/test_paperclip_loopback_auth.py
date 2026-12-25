"""Tests for loopback Paperclip owner auth with an HTTPS public origin."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

import pytest

from control_plane.clients import paperclip
from control_plane.host import config, delivery, zulip_paperclip


class _AuthCapture:
    def __init__(self) -> None:
        self.origins: list[str | None] = []
        self.cookies: list[str | None] = []


def _start_server(capture: _AuthCapture) -> tuple[HTTPServer, str]:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, _fmt: str, *_args: Any) -> None:
            return

        def do_POST(self) -> None:
            capture.origins.append(self.headers.get("Origin"))
            length = int(self.headers.get("Content-Length", "0"))
            _ = self.rfile.read(length)
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header(
                "Set-Cookie",
                "__Secure-paperclip.session_token=tok123; Path=/; Secure; HttpOnly",
            )
            self.end_headers()
            self.wfile.write(b'{"user":{"email":"owner@example.com"}}')

        def do_GET(self) -> None:
            capture.origins.append(self.headers.get("Origin"))
            capture.cookies.append(self.headers.get("Cookie"))
            status = 200 if self.headers.get("Cookie") else 403
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"ok": status == 200}).encode("utf-8"))

    server = HTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, f"http://127.0.0.1:{port}"


def test_paperclip_owner_loopback_sends_public_origin_and_secure_cookie() -> None:
    capture = _AuthCapture()
    server, origin = _start_server(capture)
    try:
        call = paperclip.paperclip_owner(
            origin,
            "owner@example.com",
            "pw",
            public_origin="https://paperclip.example.com/subpath",
        )
        assert call("/api/companies/c1/chat-endpoints") == {"ok": True}
    finally:
        server.shutdown()
        server.server_close()

    assert capture.origins == [
        "https://paperclip.example.com",
        "https://paperclip.example.com",
    ]
    assert capture.cookies == ["__Secure-paperclip.session_token=tok123"]


def test_paperclip_owner_non_loopback_http_refuses_secure_cookie(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen_policies: list[object] = []

    class FakeClient:
        def __init__(self, _origin: str, **kwargs: Any) -> None:
            seen_policies.append(kwargs.get("cookie_policy"))

        def request(self, *_args: Any, **_kwargs: Any) -> Any:
            return type("Resp", (), {"status": 200, "data": {}, "headers": {}})()

        def call(self, *_args: Any, **_kwargs: Any) -> Any:
            return {}

    monkeypatch.setattr(paperclip, "JsonClient", FakeClient)
    paperclip.paperclip_owner(
        "http://paperclip.internal:3100",
        "owner@example.com",
        "pw",
        public_origin="https://paperclip.example.com",
    )
    assert seen_policies == [None]


def test_paperclip_from_env_forwards_public_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, Any] = {}

    def fake_owner(origin: str, email: str, password: str, **kwargs: Any) -> Any:
        captured.update(origin=origin, email=email, password=password, **kwargs)
        return lambda *_a, **_k: {}

    monkeypatch.setattr(paperclip, "paperclip_owner", fake_owner)
    monkeypatch.setenv("PAPERCLIP_API_URL", "http://127.0.0.1:3100")
    monkeypatch.setenv("PAPERCLIP_PUBLIC_URL", "https://paperclip.example.com")
    monkeypatch.setenv("PAPERCLIP_OWNER_EMAIL", "owner@example.com")
    monkeypatch.setenv("PAPERCLIP_OWNER_PASSWORD", "pw")

    paperclip.paperclip_from_env()
    assert captured["public_origin"] == "https://paperclip.example.com"


def test_host_zulip_and_delivery_forward_public_url(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    delivery_env = tmp_path / "delivery.env"
    delivery_env.write_text(
        "PAPERCLIP_OWNER_EMAIL=owner@example.com\nPAPERCLIP_OWNER_PASSWORD=pw\n",
        encoding="utf-8",
    )
    delivery_env.chmod(0o600)
    zulip_env = tmp_path / "lead-zulip.env"
    zulip_env.write_text("ZULIP_API_KEY=dummy\n", encoding="utf-8")
    zulip_env.chmod(0o600)
    cfg_path = tmp_path / "host.yml"
    cfg_path.write_text(
        f"""name: demo
state_dir: {tmp_path}/state
models:
  m:
    provider: openrouter
    name: openai/gpt-4o-mini
default_model: m
paperclip:
  port: 3100
  public_url: https://paperclip.example.com
  company_id: company-1
  project_id: project-1
hermes:
  runtime: host
  profiles:
    - id: lead
      name: Lead
      role: lead
      port: 8642
      paperclip:
        agent_id: agent-lead
      zulip:
        email: lead-bot@chat.example.com
        env_file: {zulip_env}
zulip:
  enabled: true
  ingress: paperclip
  url: https://chat.example.com
git_provider:
  kind: github
  repository: org/repo
delivery:
  enabled: true
  env_file: {delivery_env}
""",
        encoding="utf-8",
    )
    cfg = config.load(cfg_path)
    unit = delivery.delivery_service_unit(cfg, tmp_path)
    assert "PAPERCLIP_PUBLIC_URL=https://paperclip.example.com" in unit

    seen_public: list[str | None] = []

    def fake_owner(
        _origin: str, _email: str, _password: str, *, public_origin: str | None = None
    ) -> Any:
        seen_public.append(public_origin)
        return lambda _path, *_a, **_k: []

    monkeypatch.delenv("PAPERCLIP_OWNER_EMAIL", raising=False)
    monkeypatch.delenv("PAPERCLIP_OWNER_PASSWORD", raising=False)
    monkeypatch.setattr(zulip_paperclip, "paperclip_owner", fake_owner)
    zulip_paperclip.doctor_paperclip_zulip(cfg)
    assert seen_public == ["https://paperclip.example.com"]
