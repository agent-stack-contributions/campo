"""Tests for host Zulip internal URL routing and non-redirecting SSO health checks."""

from __future__ import annotations

import http.server
import io
import shutil
import threading
import urllib.error
import urllib.request
import urllib.response
from dataclasses import replace
from email.message import Message
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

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

    probe = MagicMock(return_value=(True, "HTTP 200"))
    monkeypatch.setattr(cli, "zulip_server_health", probe)
    monkeypatch.setattr(cli, "_http_health", lambda _url: (True, "HTTP 200"))
    results = {r.component: r for r in cli.run_doctor(cfg)}
    assert results["zulip"].ok is True
    probe.assert_called_once_with(
        "https://zulip.internal.local/api/v1/server_settings",
        timeout=cli.PROBE_TIMEOUT_SECONDS,
        public_url=cfg.zulip.url,
    )


@pytest.mark.parametrize(
    ("internal", "api", "expected_host"),
    [
        ("https://internal.local", "http://127.0.0.1:8080", "chat.example.com"),
        (None, "http://127.0.0.1:8080", "chat.example.com"),
        (None, "https://chat.example.com", None),
    ],
)
def test_doctor_direct_origin(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    internal: str | None,
    api: str,
    expected_host: str | None,
) -> None:
    raw = _zulip_raw(tmp_path, internal_url=internal)
    cfg = config.load(_write_yaml(tmp_path / "direct.yml", raw))
    monkeypatch.setattr(cli, "_http_health", lambda _url: (True, "HTTP 200"))
    discussions = replace(cfg.zulip.discussions, enabled=True, zulip_api_url=api)
    cfg = replace(cfg, zulip=replace(cfg.zulip, discussions=discussions))
    monkeypatch.setattr(cli, "doctor_discussions", lambda _cfg: [])
    opener = MagicMock()
    response = opener.open.return_value.__enter__.return_value
    response.status = 200
    response.read.return_value = b'{"result":"success"}'
    monkeypatch.setattr(urllib.request, "build_opener", lambda *_args: opener)
    results = {r.component: r for r in cli.run_doctor(cfg)}
    assert results["zulip"].ok
    opener.open.assert_called_once()
    request = opener.open.call_args.args[0]
    assert request.full_url == f"{internal or api}/api/v1/server_settings"
    assert request.get_header("Host") == expected_host


@pytest.mark.parametrize("settings", [{"enabled": False}, {}], ids=["off", "omitted"])
def test_doctor_direct_origin_from_disabled_discussions_yaml(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, settings: dict[str, bool]
) -> None:
    # Regression: the disabled path used to return early and drop
    # zulip_api_url, so doctor fell back to the SSO-gated public URL.
    raw = _zulip_raw(tmp_path)
    raw["zulip"]["discussions"] = {
        **settings,
        "zulip_api_url": "http://127.0.0.1:8080/",
    }
    cfg = config.load(_write_yaml(tmp_path / "disabled.yml", raw))
    assert cfg.zulip.discussions.enabled is False
    assert cfg.zulip.discussions.zulip_api_url == "http://127.0.0.1:8080"
    assert zulip_health.resolve_doctor_origin(cfg.zulip) == (
        "http://127.0.0.1:8080",
        True,
    )
    monkeypatch.setattr(cli, "_http_health", lambda _url: (True, "HTTP 200"))
    opener = MagicMock()
    response = opener.open.return_value.__enter__.return_value
    response.status = 200
    response.read.return_value = b'{"result":"success"}'
    monkeypatch.setattr(urllib.request, "build_opener", lambda *_args: opener)
    results = {r.component: r for r in cli.run_doctor(cfg)}
    assert results["zulip"].ok
    request = opener.open.call_args.args[0]
    assert request.full_url == "http://127.0.0.1:8080/api/v1/server_settings"
    assert request.get_header("Host") == "chat.example.com"


@pytest.mark.parametrize("field", ["url", "internal_url", "discussions.zulip_api_url"])
@pytest.mark.parametrize(
    "address",
    [
        "ftp://bad",
        "http://[::1",
        "http://:80",
        "http://localhost:65536",
        "http://localhost#test",
        "http://localhost?test",
        "http://localhost/caf\u00e9",
        "https://sample-user@localhost",
        "https://sample-user:sample-pass@localhost",
    ],
)
def test_load_rejects_invalid_zulip_address(
    tmp_path: Path, field: str, address: str
) -> None:
    raw = _zulip_raw(tmp_path, internal_url="http://127.0.0.1:8080")
    zulip = raw["zulip"]
    zulip["discussions"] = {"enabled": False}
    if field == "discussions.zulip_api_url":
        zulip["discussions"]["zulip_api_url"] = address
    else:
        zulip[field] = address
    with pytest.raises(ValueError, match=r"^zulip\.") as error:
        config.load(_write_yaml(tmp_path / "bad-address.yml", raw))
    message = str(error.value)
    assert message.startswith(f"zulip.{field} ")
    assert address not in message
    assert "sample-user" not in message
    assert "sample-pass" not in message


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


def test_doctor_survives_short_zulip_response(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(200)
            self.send_header("Content-Length", "11")
            self.end_headers()
            self.wfile.write(b"{")

    with http.server.HTTPServer(("127.0.0.1", 0), Handler) as server:
        origin = f"http://127.0.0.1:{server.server_port}"
        raw = _zulip_raw(tmp_path)
        raw["zulip"]["discussions"] = {"enabled": False, "zulip_api_url": origin}
        cfg = config.load(_write_yaml(tmp_path / "short.yml", raw))
        monkeypatch.setattr(cli, "_http_health", lambda _url: (True, "HTTP 200"))
        monkeypatch.setenv("no_proxy", "127.0.0.1")
        probe = MagicMock(wraps=zulip_health.zulip_server_health)
        monkeypatch.setattr(cli, "zulip_server_health", probe)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            results = {r.component: r for r in cli.run_doctor(cfg)}
        finally:
            server.shutdown()
            thread.join()
    probe.assert_called_once()
    assert probe.call_args.args[0] == f"{origin}/api/v1/server_settings"
    assert not results["zulip"].ok
    assert "IncompleteRead" in results["zulip"].detail
    assert results["paperclip"].ok
    assert "hermes:lead" in results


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
