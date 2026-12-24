"""Tests for host Zulip internal URL routing and non-redirecting SSO health checks."""

from __future__ import annotations

import shutil
import urllib.error
import urllib.request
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
