"""Tests for Paperclip-owned Zulip chat-endpoint reconciliation on connected hosts."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

from control_plane.clients.http import ClientError
from control_plane.host import cli, config, zulip_paperclip


def _write_yaml(path: Path, data: dict[str, Any]) -> Path:
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    return path


def _host_cfg(
    tmp_path: Path, *, with_key: bool = True, delivery_env: Path | None = None
) -> config.HostConfig:
    lead_env = tmp_path / "lead.env"
    lead_env.write_text("PAPERCLIP_API_KEY=paperclip-runtime-key\n", encoding="utf-8")
    lead_env.chmod(0o600)
    zulip_env = tmp_path / "lead-zulip.env"
    if with_key:
        zulip_env.write_text("ZULIP_API_KEY=zulip-secret-value\n", encoding="utf-8")
        zulip_env.chmod(0o600)
    raw: dict[str, Any] = {
        "name": "dev-vm",
        "state_dir": str(tmp_path / "state"),
        "paperclip": {
            "port": 3100,
            "public_url": "http://127.0.0.1:3100",
            "company_id": "co-1",
            "project_id": "proj-1",
        },
        "zulip": {
            "enabled": True,
            "ingress": "paperclip",
            "url": "https://zulip.example.internal",
            "chatmode": "oncall",
            "dm_policy": "allowlist",
        },
        "hermes": {
            "runtime": "host",
            "executable": "hermes",
            "profiles": [
                {
                    "id": "lead",
                    "name": "Lead Engineer",
                    "role": "lead",
                    "port": 8642,
                    "model": {"provider": "openai-codex", "name": "gpt-5.4"},
                    "env_file": str(lead_env),
                    "paperclip": {"agent_id": "agent-lead", "mcp_enabled": True},
                    "zulip": {
                        "email": "lead-bot@zulip.example.internal",
                        "env_file": str(zulip_env),
                    },
                }
            ],
        },
    }
    if delivery_env is not None:
        raw["git_provider"] = {
            "kind": "github",
            "repository": "org/repo",
            "token_env": "GITHUB_TOKEN",
        }
        raw["delivery"] = {
            "enabled": True,
            "company_id": "co-1",
            "project_id": "proj-1",
            "env_file": str(delivery_env),
        }
    return config.load(_write_yaml(tmp_path / "host.yml", raw))


def test_sync_zulip_endpoints_creates_configures_and_stays_idempotent(
    tmp_path: Path,
) -> None:
    cfg = _host_cfg(tmp_path)
    calls: list[tuple[str | None, str, Any]] = []
    endpoints: list[dict[str, Any]] = []

    def fake_call(path: str, body: Any = None, method: str | None = None) -> Any:
        calls.append((method, path, body))
        if path == "/api/instance/settings/experimental":
            return {"enableChatConnectors": True}
        if (
            path == "/api/companies/co-1/chat-endpoints"
            and method is None
            and body is None
        ):
            return list(endpoints)
        if path == "/api/companies/co-1/chat-endpoints" and body is not None:
            ep = {
                "id": "ep-1",
                "provider": body["provider"],
                "assignedAgentId": body["assignedAgentId"],
                "status": "draft",
                "setup": {"step": "provider_setup"},
            }
            endpoints.append(ep)
            return ep
        if path == "/api/chat-endpoints/ep-1" and method == "PATCH":
            return endpoints[0]
        if path == "/api/chat-endpoints/ep-1/setup":
            assert body["action"] == "configure"
            assert body["credentials"] == {
                "siteUrl": "https://zulip.example.internal",
                "botEmail": "lead-bot@zulip.example.internal",
                "apiKey": "zulip-secret-value",
            }
            endpoints[0] = {
                "id": "ep-1",
                "provider": "zulip",
                "assignedAgentId": "agent-lead",
                "status": "verifying",
                "providerAccountId": "https://zulip.example.internal",
                "botUsername": "lead-bot@zulip.example.internal",
                "setup": {"step": "test"},
            }
            return endpoints[0]
        raise AssertionError(f"Unexpected call: {method} {path} {body}")

    first = zulip_paperclip.sync_zulip_endpoints(cfg, fake_call)
    assert first == [
        {
            "profile": "lead",
            "endpoint_id": "ep-1",
            "status": "verifying",
            "step": "test",
            "action": "created+configure",
        }
    ]
    assert (
        "PATCH",
        "/api/instance/settings/experimental",
        {"enableChatConnectors": True},
    ) in calls
    assert (
        "PATCH",
        "/api/chat-endpoints/ep-1",
        {
            "requireAtMention": True,
            "allowDirectMessages": True,
            "allowAgentMentions": True,
            "maxAgentHandoffs": 12,
            "agentHandoffWindowSeconds": 900,
        },
    ) in calls
    for method, path, body in calls:
        if method == "PATCH" and path == "/api/chat-endpoints/ep-1":
            assert "allowGroupChats" not in body

    # Once active with the same siteUrl + botEmail, repeated sync leaves it unchanged.
    endpoints[0]["status"] = "active"
    endpoints[0]["setup"] = {"step": "complete"}
    calls.clear()
    second = zulip_paperclip.sync_zulip_endpoints(cfg, fake_call)
    assert second == [
        {
            "profile": "lead",
            "endpoint_id": "ep-1",
            "status": "active",
            "step": "complete",
            "action": "unchanged",
        }
    ]
    assert not any(path.endswith("/setup") for _, path, _ in calls)


def test_sync_zulip_endpoints_rejects_insecure_or_missing_env_file(
    tmp_path: Path,
) -> None:
    cfg = _host_cfg(tmp_path, with_key=False)
    # Even if ZULIP_API_KEY sits in Hermes runtime env_file, sync must refuse it.
    (tmp_path / "lead.env").write_text(
        "PAPERCLIP_API_KEY=runtime-key\nZULIP_API_KEY=should-not-be-used\n",
        encoding="utf-8",
    )
    (tmp_path / "lead.env").chmod(0o600)
    with pytest.raises(ValueError, match="missing"):
        zulip_paperclip.sync_zulip_endpoints(cfg, lambda *_a, **_k: {})

    zulip_env = tmp_path / "lead-zulip.env"
    zulip_env.write_text("ZULIP_API_KEY=secret-abc\n", encoding="utf-8")
    zulip_env.chmod(0o644)
    with pytest.raises(ValueError, match="insecure mode"):
        zulip_paperclip.sync_zulip_endpoints(cfg, lambda *_a, **_k: {})

    # Doctor checks zulip.env_file and flags ZULIP_API_KEY leaked into profile.env_file.
    zulip_env.chmod(0o600)
    checks = {c.component: c for c in zulip_paperclip.doctor_paperclip_zulip(cfg)}
    assert checks["zulip:lead:env"].ok is True
    assert checks["zulip:lead:boundary"].ok is False
    assert "ZULIP_API_KEY is present" in checks["zulip:lead:boundary"].detail


def test_doctor_paperclip_zulip_probes_env_and_live_endpoints(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    delivery_env = tmp_path / "delivery.env"
    delivery_env.write_text(
        "PAPERCLIP_API_KEY=k\nGITHUB_TOKEN=g\n"
        "PAPERCLIP_OWNER_EMAIL=owner@example.com\n"
        "PAPERCLIP_OWNER_PASSWORD=pw\n",
        encoding="utf-8",
    )
    delivery_env.chmod(0o600)
    cfg = _host_cfg(tmp_path, delivery_env=delivery_env)

    # Without owner credentials, doctor still checks the 0600 env file and skips live API probe cleanly.
    monkeypatch.delenv("PAPERCLIP_OWNER_EMAIL", raising=False)
    monkeypatch.delenv("PAPERCLIP_OWNER_PASSWORD", raising=False)
    no_auth_cfg = _host_cfg(tmp_path)
    no_auth = {
        c.component: c for c in zulip_paperclip.doctor_paperclip_zulip(no_auth_cfg)
    }
    assert no_auth["zulip:lead:env"].ok is True
    assert no_auth["zulip:paperclip"].ok is True
    assert "skipped live probe" in no_auth["zulip:paperclip"].detail

    # With delivery env owner credentials, doctor checks live endpoint statuses.
    monkeypatch.setattr(
        zulip_paperclip,
        "paperclip_owner",
        lambda _o, _e, _p, **_k: (
            lambda _path: [
                {
                    "provider": "zulip",
                    "assignedAgentId": "agent-lead",
                    "botUsername": "lead-bot@zulip.example.internal",
                    "status": "verifying",
                }
            ]
        ),
    )
    verifying = {c.component: c for c in zulip_paperclip.doctor_paperclip_zulip(cfg)}
    assert verifying["zulip:lead"].ok is False
    assert verifying["zulip:lead"].detail == "status=verifying"

    monkeypatch.setattr(
        zulip_paperclip,
        "paperclip_owner",
        lambda _o, _e, _p, **_k: (
            lambda _path: [
                {
                    "provider": "zulip",
                    "assignedAgentId": "agent-lead",
                    "botUsername": "lead-bot@zulip.example.internal",
                    "status": "active",
                    "allowAgentMentions": True,
                    "maxAgentHandoffs": 12,
                    "agentHandoffWindowSeconds": 900,
                }
            ]
        ),
    )
    active = {c.component: c for c in zulip_paperclip.doctor_paperclip_zulip(cfg)}
    assert active["zulip:lead"].ok is True
    assert active["zulip:lead"].detail == "status=active, agent_mentions=on (12/15m)"

    def fail_owner(_o: str, _e: str, _p: str, **_k: Any) -> Any:
        raise ClientError("POST", "/api/auth/sign-in/email", 401)

    monkeypatch.setattr(zulip_paperclip, "paperclip_owner", fail_owner)
    failed = {c.component: c for c in zulip_paperclip.doctor_paperclip_zulip(cfg)}
    assert failed["zulip:paperclip"].ok is False


def test_apply_live_and_plan_wire_paperclip_zulip_ingress(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = _host_cfg(tmp_path)
    plan = cli._plan_payload(cfg)
    assert plan["zulip"] == {
        "enabled": True,
        "ingress": "paperclip",
        "url": "https://zulip.example.internal",
    }

    monkeypatch.setattr(cli, "_require_bin", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(subprocess, "run", lambda *_a, **_k: None)
    synced_called: list[str] = []

    def _record_sync(host_cfg: config.HostConfig) -> list[dict[str, Any]]:
        synced_called.append(host_cfg.zulip.ingress)
        return []

    monkeypatch.setattr(
        cli,
        "sync_host_zulip_if_configured",
        _record_sync,
    )
    cli._apply_live(
        cfg,
        {
            "paperclip_compose": "pc.yml",
            "systemd_units": [],
            "hermes_compose": None,
            "delivery_units": [],
        },
    )
    assert synced_called == ["paperclip"]
    cli._print_plan(plan, as_json=False)
    assert (
        "Zulip: https://zulip.example.internal (ingress=paperclip)"
        in capsys.readouterr().out
    )


def test_sync_zulip_endpoints_onmessage_disabled_dm_and_reconnect_states(
    tmp_path: Path,
) -> None:
    lead_env = tmp_path / "lead.env"
    lead_env.write_text("PAPERCLIP_API_KEY=runtime-key\n", encoding="utf-8")
    lead_env.chmod(0o600)
    zulip_env = tmp_path / "lead-zulip.env"
    zulip_env.write_text("ZULIP_API_KEY=zulip-secret-value\n", encoding="utf-8")
    zulip_env.chmod(0o600)
    raw: dict[str, Any] = {
        "name": "dev-vm",
        "state_dir": str(tmp_path / "state"),
        "paperclip": {
            "port": 3100,
            "public_url": "http://127.0.0.1:3100",
            "company_id": "co-1",
            "project_id": "proj-1",
        },
        "zulip": {
            "enabled": True,
            "ingress": "paperclip",
            "url": "https://zulip.example.internal",
            "chatmode": "onmessage",
            "dm_policy": "disabled",
        },
        "hermes": {
            "runtime": "host",
            "executable": "hermes",
            "profiles": [
                {
                    "id": "lead",
                    "name": "Lead Engineer",
                    "role": "lead",
                    "port": 8642,
                    "model": {"provider": "openai-codex", "name": "gpt-5.4"},
                    "env_file": str(lead_env),
                    "paperclip": {"agent_id": "agent-lead", "mcp_enabled": True},
                    "zulip": {
                        "email": "lead-bot@zulip.example.internal",
                        "env_file": str(zulip_env),
                    },
                }
            ],
        },
    }
    cfg = config.load(_write_yaml(tmp_path / "host-reconnect.yml", raw))

    def _run_case(initial_ep: dict[str, Any]) -> tuple[list[Any], list[dict[str, Any]]]:
        calls: list[Any] = []
        current = dict(initial_ep)

        def fake_call(path: str, body: Any = None, method: str | None = None) -> Any:
            calls.append((method, path, body))
            if path == "/api/instance/settings/experimental":
                return {"enableChatConnectors": True}
            if path == "/api/companies/co-1/chat-endpoints" and body is None:
                return [current]
            if path == "/api/chat-endpoints/ep-1" and method == "PATCH":
                return current
            if path == "/api/chat-endpoints/ep-1/setup":
                assert body["action"] == "reconnect"
                return {
                    **current,
                    "status": "verifying",
                    "providerAccountId": "https://zulip.example.internal",
                    "botUsername": "lead-bot@zulip.example.internal",
                    "setup": {"step": "test"},
                }
            raise AssertionError(f"Unexpected call: {method} {path} {body}")

        result = zulip_paperclip.sync_zulip_endpoints(cfg, fake_call)
        return calls, result

    # 1. Re-applying a `verifying` endpoint with matching siteUrl + botEmail leaves it
    # unchanged so in-progress setup tests and queues are not reset.
    calls_v, res_v = _run_case(
        {
            "id": "ep-1",
            "provider": "zulip",
            "assignedAgentId": "agent-lead",
            "status": "verifying",
            "providerAccountId": "https://zulip.example.internal",
            "botUsername": "lead-bot@zulip.example.internal",
        }
    )
    assert (
        "PATCH",
        "/api/chat-endpoints/ep-1",
        {
            "requireAtMention": False,
            "allowDirectMessages": False,
            "allowAgentMentions": True,
            "maxAgentHandoffs": 12,
            "agentHandoffWindowSeconds": 900,
        },
    ) in calls_v
    assert res_v[0]["action"] == "unchanged"
    assert res_v[0]["status"] == "verifying"
    assert not any(path.endswith("/setup") for _, path, _ in calls_v)

    # 1b. A `verifying` endpoint whose siteUrl or botEmail changed still sends `reconnect`.
    _, res_v_changed = _run_case(
        {
            "id": "ep-1",
            "provider": "zulip",
            "assignedAgentId": "agent-lead",
            "status": "verifying",
            "providerAccountId": "https://old-zulip.example.internal",
            "botUsername": "lead-bot@zulip.example.internal",
        }
    )
    assert res_v_changed[0]["action"] == "reconnect"

    # 2. `attention` endpoint sends `reconnect`.
    _, res_a = _run_case(
        {
            "id": "ep-1",
            "provider": "zulip",
            "assignedAgentId": "agent-lead",
            "status": "attention",
            "providerAccountId": "https://zulip.example.internal",
            "botUsername": "lead-bot@zulip.example.internal",
        }
    )
    assert res_a[0]["action"] == "reconnect"

    # 3. `active` endpoint whose siteUrl or botEmail changed sends `reconnect`.
    _, res_site = _run_case(
        {
            "id": "ep-1",
            "provider": "zulip",
            "assignedAgentId": "agent-lead",
            "status": "active",
            "providerAccountId": "https://old-zulip.example.internal",
            "botUsername": "lead-bot@zulip.example.internal",
        }
    )
    assert res_site[0]["action"] == "reconnect"

    _, res_bot = _run_case(
        {
            "id": "ep-1",
            "provider": "zulip",
            "assignedAgentId": "agent-lead",
            "status": "active",
            "providerAccountId": "https://zulip.example.internal",
            "botUsername": "old-bot@zulip.example.internal",
        }
    )
    assert res_bot[0]["action"] == "reconnect"


def test_owner_credentials_enforce_0600_and_doctor_handles_os_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("PAPERCLIP_OWNER_EMAIL", raising=False)
    monkeypatch.delenv("PAPERCLIP_OWNER_PASSWORD", raising=False)
    delivery_env = tmp_path / "delivery.env"
    delivery_env.write_text(
        "PAPERCLIP_API_KEY=k\nGITHUB_TOKEN=g\n"
        "PAPERCLIP_OWNER_EMAIL=owner@example.com\n"
        "PAPERCLIP_OWNER_PASSWORD=pw\n",
        encoding="utf-8",
    )
    delivery_env.chmod(0o644)
    cfg = _host_cfg(tmp_path, delivery_env=delivery_env)

    with pytest.raises(ValueError, match="insecure mode"):
        zulip_paperclip.resolve_owner_credentials(cfg)

    insecure = {c.component: c for c in zulip_paperclip.doctor_paperclip_zulip(cfg)}
    assert insecure["zulip:paperclip"].ok is False
    assert "insecure mode" in insecure["zulip:paperclip"].detail

    delivery_env.chmod(0o600)

    def _raise_perm(_path: Path, _key: str) -> str | None:
        raise PermissionError("permission denied")

    monkeypatch.setattr(zulip_paperclip, "read_env_file_value", _raise_perm)
    unreadable = {c.component: c for c in zulip_paperclip.doctor_paperclip_zulip(cfg)}
    assert unreadable["zulip:paperclip"].ok is False
    assert "permission denied" in unreadable["zulip:paperclip"].detail
