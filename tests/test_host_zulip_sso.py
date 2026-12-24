"""Tests for host Zulip internal URL routing and non-redirecting SSO health checks."""

from __future__ import annotations

import http.server
import io
import shutil
import threading
import urllib.error
import urllib.request
import urllib.response
from email.message import Message
from pathlib import Path
from typing import Any

import pytest
import yaml

from control_plane.host import cli, config, zulip_health, zulip_paperclip


def _write_yaml(path: Path, data: dict[str, Any]) -> Path:
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    return path


def _zulip_raw(tmp_path: Path, *, internal_url: str | None = None) -> dict[str, Any]:
    lead_env = tmp_path / "lead.env"
    lead_env.write_text("PAPERCLIP_API_KEY=runtime-key\n", encoding="utf-8")
    lead_env.chmod(0o600)
    zulip_env = tmp_path / "lead-zulip.env"
    zulip_env.write_text("ZULIP_API_KEY=zulip-secret-value\n", encoding="utf-8")
    zulip_env.chmod(0o600)
    zulip_cfg: dict[str, Any] = {
        "enabled": True,
        "ingress": "paperclip",
        "url": "https://chat.example.com/",
    }
    if internal_url is not None:
        zulip_cfg["internal_url"] = internal_url
    return {
        "name": "dev-vm",
        "state_dir": str(tmp_path / "state"),
        "paperclip": {"port": 3100, "company_id": "co-1", "project_id": "proj-1"},
        "zulip": zulip_cfg,
        "hermes": {
            "runtime": "container",
            "profiles": [
                {
                    "id": "lead",
                    "name": "Lead",
                    "role": "lead",
                    "port": 8642,
                    "model": {"provider": "openai-codex", "name": "gpt-5.4"},
                    "env_file": str(lead_env),
                    "paperclip": {"agent_id": "agent-lead"},
                    "zulip": {
                        "email": "lead-bot@chat.example.com",
                        "env_file": str(zulip_env),
                    },
                }
            ],
        },
    }


def test_internal_url_used_by_setup_plan_and_doctor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = config.load(
        _write_yaml(
            tmp_path / "sso.yml",
            _zulip_raw(tmp_path, internal_url="https://zulip.internal.local/"),
        )
    )
    assert cfg.zulip.internal_url == "https://zulip.internal.local"
    assert cli._plan_payload(cfg)["zulip"]["internal_url"] == (  # pylint: disable=protected-access
        "https://zulip.internal.local"
    )

    seen_site_urls: list[str] = []

    def fake_call(path: str, body: Any = None, method: str | None = None) -> Any:
        if path == "/api/instance/settings/experimental":
            return {"enableChatConnectors": True}
        if path == "/api/companies/co-1/chat-endpoints" and body is None:
            return []
        if path == "/api/companies/co-1/chat-endpoints" and body is not None:
            return {"id": "ep-1", "provider": "zulip", "status": "draft"}
        if path == "/api/chat-endpoints/ep-1" and method == "PATCH":
            return {"id": "ep-1", "provider": "zulip", "status": "draft"}
        if path == "/api/chat-endpoints/ep-1/setup":
            seen_site_urls.append(body["credentials"]["siteUrl"])
            return {"id": "ep-1", "status": "verifying", "setup": {"step": "test"}}
        raise AssertionError(f"Unexpected call: {method} {path}")

    zulip_paperclip.sync_zulip_endpoints(cfg, fake_call)
    assert seen_site_urls == ["https://zulip.internal.local"]

    probed: list[str] = []
    monkeypatch.setattr(shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(cli, "_tcp_open", lambda _host, _port: True)

    def _fake_probe(url: str) -> tuple[bool, str]:
        probed.append(url)
        return True, "HTTP 200"

    monkeypatch.setattr(cli, "_http_health", _fake_probe)
    results = {r.component: r for r in cli.run_doctor(cfg)}
    assert results["zulip"].ok is True
    assert "https://zulip.internal.local/api/v1/server_settings" in probed


def test_sso_probe_detects_302_and_403_and_rejects_waf_and_html(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _FakeOpener:
        def __init__(self, outcome: Any) -> None:
            self._outcome = outcome

        def open(self, _url: str, timeout: float = 3.0) -> Any:  # pylint: disable=unused-argument
            if isinstance(self._outcome, Exception):
                raise self._outcome
            return self._outcome

    class _FakeResp:
        def __init__(self, status: int, body: bytes) -> None:
            self.status = status
            self._body = body

        def read(self) -> bytes:
            return self._body

        def __enter__(self) -> _FakeResp:
            return self

        def __exit__(self, *_args: Any) -> None:
            return None

    # 302 redirect to Cloudflare Access passes as external SSO (not followed).
    redir_headers = Message()
    redir_headers["Location"] = "https://team.cloudflareaccess.com/cdn-cgi/access/login"
    monkeypatch.setattr(
        urllib.request,
        "build_opener",
        lambda *_a: _FakeOpener(
            urllib.error.HTTPError(
                "https://chat.example.com", 302, "Found", redir_headers, None
            )
        ),
    )
    ok_302, detail_302 = zulip_health.zulip_server_health(
        "https://chat.example.com/api/v1/server_settings"
    )
    assert ok_302 is True
    assert "external SSO" in detail_302

    # 403 with WAF cf-mitigated header (no SSO marker) MUST fail.
    waf_headers = Message()
    waf_headers["cf-mitigated"] = "challenge"
    monkeypatch.setattr(
        urllib.request,
        "build_opener",
        lambda *_a: _FakeOpener(
            urllib.error.HTTPError(
                "https://chat.example.com", 403, "Forbidden", waf_headers, None
            )
        ),
    )
    ok_waf, _ = zulip_health.zulip_server_health(
        "https://chat.example.com/api/v1/server_settings"
    )
    assert ok_waf is False

    # 200 HTML login page MUST fail.
    monkeypatch.setattr(
        urllib.request,
        "build_opener",
        lambda *_a: _FakeOpener(_FakeResp(200, b"<html>Sign in</html>")),
    )
    ok_html, detail_html = zulip_health.zulip_server_health(
        "https://chat.example.com/api/v1/server_settings"
    )
    assert ok_html is False
    assert "non-JSON" in detail_html

    # Valid JSON 200 passes.
    monkeypatch.setattr(
        urllib.request,
        "build_opener",
        lambda *_a: _FakeOpener(_FakeResp(200, b'{"result":"success"}')),
    )
    ok_json, _ = zulip_health.zulip_server_health(
        "https://chat.example.com/api/v1/server_settings"
    )
    assert ok_json is True


def test_no_redirect_handler_stops_real_302_and_rejects_plain_http() -> None:
    hits = 0

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            nonlocal hits
            hits += 1
            self.send_response(302)
            self.send_header(
                "Location", "https://team.cloudflareaccess.com/cdn-cgi/access/login"
            )
            self.end_headers()

        def log_message(self, _format: str, *_args: Any) -> None:
            return None

    server = http.server.HTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        port = server.server_address[1]
        ok, detail = zulip_health.zulip_server_health(
            f"http://127.0.0.1:{port}/api/v1/server_settings"
        )
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
    assert hits == 1
    assert ok is False
    assert "HTTP 302" in detail


@pytest.mark.parametrize(
    ("status", "headers", "expected"),
    [
        (
            302,
            [("Location", "https://team.cloudflareaccess.com/cdn-cgi/access/login")],
            True,
        ),
        (
            302,
            [("Location", "https://accounts.google.com/o/oauth2/auth")],
            True,
        ),
        (
            302,
            [("Location", "/cdn-cgi/access/login?kid=abc")],
            True,
        ),
        (
            401,
            [("CF-Access-Domain", "team.cloudflareaccess.com")],
            True,
        ),
        (
            403,
            [("CF-Access-Domain", "team.cloudflareaccess.com")],
            True,
        ),
        (
            401,
            [
                ("WWW-Authenticate", 'Basic realm="x"'),
                (
                    "WWW-Authenticate",
                    'Bearer realm="https://team.cloudflareaccess.com"',
                ),
            ],
            True,
        ),
        (
            403,
            [
                (
                    "WWW-Authenticate",
                    'Bearer realm="https://team.cloudflareaccess.com"',
                ),
                ("WWW-Authenticate", 'Basic realm="x"'),
            ],
            True,
        ),
        (
            302,
            [("Location", "https://evilcloudflareaccess.com/login")],
            False,
        ),
        (
            302,
            [("Location", "https://accounts.google.com.evil.test/oauth")],
            False,
        ),
        (
            302,
            [("Location", "https://evil.example/?next=cloudflareaccess.com")],
            False,
        ),
        (
            302,
            [("Location", "https://evil.example/?r=/cdn-cgi/access/login")],
            False,
        ),
        (
            302,
            [("Location", "https://evil.example/cdn-cgi/access/login?kid=abc")],
            False,
        ),
        (
            302,
            [("Location", "https://chat.example.com/cdn-cgi/access/login?kid=abc")],
            True,
        ),
        (
            302,
            [("Location", "http://team.cloudflareaccess.com/cdn-cgi/access/login")],
            False,
        ),
    ],
)
def test_sso_gate_through_real_no_redirect_opener(
    status: int,
    headers: list[tuple[str, str]],
    expected: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _SyntheticHTTPSHandler(urllib.request.HTTPSHandler):
        def https_open(self, req: urllib.request.Request) -> Any:
            msg = Message()
            for key, value in headers:
                msg.add_header(key, value)
            resp = urllib.response.addinfourl(
                io.BytesIO(b""), msg, req.full_url, code=status
            )
            setattr(resp, "msg", "Synthetic")  # noqa: B010 -- HTTPResponse attr expected by urllib
            return resp

    real_build_opener = urllib.request.build_opener
    monkeypatch.setattr(
        urllib.request,
        "build_opener",
        lambda *handlers: real_build_opener(*handlers, _SyntheticHTTPSHandler()),
    )
    ok, detail = zulip_health.zulip_server_health(
        "https://chat.example.com/api/v1/server_settings"
    )
    assert ok is expected
    if expected:
        assert "external SSO" in detail
    else:
        assert f"HTTP {status}" in detail


def test_internal_url_rejected_for_hermes_ingress(tmp_path: Path) -> None:
    raw = _zulip_raw(tmp_path, internal_url="http://127.0.0.1:9991")
    raw["zulip"]["ingress"] = "hermes"
    with pytest.raises(ValueError, match=r"zulip\.internal_url is only supported"):
        config.load(_write_yaml(tmp_path / "hermes-zulip.yml", raw))


def test_doctor_routes_https_without_internal_url_to_zulip_server_health(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = config.load(_write_yaml(tmp_path / "sso.yml", _zulip_raw(tmp_path)))
    seen: list[str] = []
    monkeypatch.setattr(shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(cli, "_tcp_open", lambda _host, _port: True)
    monkeypatch.setattr(cli, "_http_health", lambda _url: (True, "HTTP 200"))

    def fake_zulip_health(url: str, *, timeout: float = 3.0) -> tuple[bool, str]:
        assert timeout > 0
        seen.append(url)
        return True, "HTTP 302 behind external SSO"

    monkeypatch.setattr(cli, "zulip_server_health", fake_zulip_health)
    results = {r.component: r for r in cli.run_doctor(cfg)}
    assert results["zulip"].ok is True
    assert seen == ["https://chat.example.com/api/v1/server_settings"]


def test_doctor_skips_zulip_server_health_for_hermes_ingress(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    raw = _zulip_raw(tmp_path)
    raw["zulip"]["ingress"] = "hermes"
    raw["hermes"]["profiles"][0]["zulip"].pop("env_file", None)
    cfg = config.load(_write_yaml(tmp_path / "hermes-sso.yml", raw))
    monkeypatch.setattr(shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(cli, "_tcp_open", lambda _host, _port: True)
    monkeypatch.setattr(
        cli,
        "zulip_server_health",
        lambda *_a, **_kw: (_ for _ in ()).throw(
            AssertionError("should not be called")
        ),
    )
    monkeypatch.setattr(cli, "_http_health", lambda _url: (False, "HTTP 302"))
    results = {r.component: r for r in cli.run_doctor(cfg)}
    assert results["zulip"].ok is False
