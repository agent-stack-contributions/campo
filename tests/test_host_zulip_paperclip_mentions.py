"""Tests for Paperclip Zulip peer-agent mention overrides and drift checks."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml

from control_plane.host import config, zulip_paperclip


def _write_cfg(
    tmp_path: Path,
    *,
    zulip_overrides: dict[str, Any] | None = None,
    rev_overrides: dict[str, Any] | None = None,
    delivery_env: Path | None = None,
) -> config.HostConfig:
    lead_env = tmp_path / "lead.env"
    lead_env.write_text("PAPERCLIP_API_KEY=k1\n", encoding="utf-8")
    lead_env.chmod(0o600)
    zulip_env = tmp_path / "zulip.env"
    zulip_env.write_text("ZULIP_API_KEY=z1\n", encoding="utf-8")
    zulip_env.chmod(0o600)
    zulip_cfg: dict[str, Any] = {
        "enabled": True,
        "ingress": "paperclip",
        "url": "https://zulip.example.internal",
    }
    if zulip_overrides:
        zulip_cfg.update(zulip_overrides)
    rev_zulip: dict[str, Any] = {
        "email": "rev-bot@zulip.example.internal",
        "env_file": str(zulip_env),
    }
    if rev_overrides:
        rev_zulip.update(rev_overrides)
    raw: dict[str, Any] = {
        "name": "dev-vm",
        "state_dir": str(tmp_path / "state"),
        "paperclip": {
            "port": 3100,
            "public_url": "http://127.0.0.1:3100",
            "company_id": "co-1",
            "project_id": "proj-1",
        },
        "zulip": zulip_cfg,
        "hermes": {
            "runtime": "host",
            "executable": "hermes",
            "profiles": [
                {
                    "id": "lead",
                    "name": "Lead",
                    "role": "lead",
                    "port": 8642,
                    "model": {"provider": "openai-codex", "name": "gpt-5.4"},
                    "env_file": str(lead_env),
                    "paperclip": {"agent_id": "agent-lead", "mcp_enabled": True},
                    "zulip": {
                        "email": "lead-bot@zulip.example.internal",
                        "env_file": str(zulip_env),
                    },
                },
                {
                    "id": "rev",
                    "name": "Reviewer",
                    "role": "reviewer",
                    "port": 8643,
                    "model": {"provider": "openai-codex", "name": "gpt-5.4"},
                    "env_file": str(lead_env),
                    "paperclip": {"agent_id": "agent-rev", "mcp_enabled": True},
                    "zulip": rev_zulip,
                },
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
    path = tmp_path / "host-mentions.yml"
    path.write_text(yaml.safe_dump(raw, sort_keys=False), encoding="utf-8")
    return config.load(path)


def test_sync_zulip_endpoints_custom_agent_mentions_and_profile_override(
    tmp_path: Path,
) -> None:
    cfg = _write_cfg(
        tmp_path,
        zulip_overrides={
            "allow_agent_mentions": False,
            "max_agent_handoffs": 6,
            "agent_handoff_window_minutes": 30,
        },
        rev_overrides={
            "allow_agent_mentions": True,
            "max_agent_handoffs": 2,
            "agent_handoff_window_minutes": 5,
        },
    )
    patches: dict[str, dict[str, Any]] = {}

    def fake_call(path: str, body: Any = None, method: str | None = None) -> Any:
        if path == "/api/instance/settings/experimental":
            return {"enableChatConnectors": True}
        if path == "/api/companies/co-1/chat-endpoints" and body is None:
            return [
                {
                    "id": "ep-lead",
                    "provider": "zulip",
                    "assignedAgentId": "agent-lead",
                    "status": "active",
                    "providerAccountId": "https://zulip.example.internal",
                    "botUsername": "lead-bot@zulip.example.internal",
                },
                {
                    "id": "ep-rev",
                    "provider": "zulip",
                    "assignedAgentId": "agent-rev",
                    "status": "active",
                    "providerAccountId": "https://zulip.example.internal",
                    "botUsername": "rev-bot@zulip.example.internal",
                },
            ]
        if method == "PATCH" and path.startswith("/api/chat-endpoints/"):
            eid = path.rsplit("/", 1)[-1]
            patches[eid] = body
            return {
                "id": eid,
                "status": "active",
                "providerAccountId": "https://zulip.example.internal",
                "botUsername": (
                    "lead-bot@zulip.example.internal"
                    if eid == "ep-lead"
                    else "rev-bot@zulip.example.internal"
                ),
            }
        raise AssertionError(f"Unexpected call: {method} {path} {body}")

    results = zulip_paperclip.sync_zulip_endpoints(cfg, fake_call)
    assert [r["action"] for r in results] == ["unchanged", "unchanged"]
    assert patches["ep-lead"] == {
        "requireAtMention": True,
        "allowDirectMessages": True,
        "allowAgentMentions": False,
        "maxAgentHandoffs": 6,
        "agentHandoffWindowSeconds": 1800,
    }
    assert patches["ep-rev"] == {
        "requireAtMention": True,
        "allowDirectMessages": True,
        "allowAgentMentions": True,
        "maxAgentHandoffs": 2,
        "agentHandoffWindowSeconds": 300,
    }


@pytest.mark.parametrize(
    ("ep_fields", "expected_msg"),
    [
        (
            {
                "allowAgentMentions": False,
                "maxAgentHandoffs": 12,
                "agentHandoffWindowSeconds": 900,
            },
            "allowAgentMentions=False (expected True)",
        ),
        (
            {
                "allowAgentMentions": True,
                "maxAgentHandoffs": 4,
                "agentHandoffWindowSeconds": 900,
            },
            "maxAgentHandoffs=4 (expected 12)",
        ),
        (
            {
                "allowAgentMentions": True,
                "maxAgentHandoffs": 12,
                "agentHandoffWindowSeconds": 300,
            },
            "agentHandoffWindowSeconds=300 (expected 900)",
        ),
        ({}, "does not expose allowAgentMentions"),
    ],
)
def test_doctor_flags_agent_mention_policy_drift(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    ep_fields: dict[str, Any],
    expected_msg: str,
) -> None:
    delivery_env = tmp_path / "delivery.env"
    delivery_env.write_text(
        "PAPERCLIP_API_KEY=k\nGITHUB_TOKEN=g\n"
        "PAPERCLIP_OWNER_EMAIL=owner@example.com\n"
        "PAPERCLIP_OWNER_PASSWORD=pw\n",
        encoding="utf-8",
    )
    delivery_env.chmod(0o600)
    cfg = _write_cfg(tmp_path, delivery_env=delivery_env)
    endpoints = [
        {
            "provider": "zulip",
            "assignedAgentId": "agent-lead",
            "botUsername": "lead-bot@zulip.example.internal",
            "status": "active",
            **ep_fields,
        },
        {
            "provider": "zulip",
            "assignedAgentId": "agent-rev",
            "botUsername": "rev-bot@zulip.example.internal",
            "status": "active",
            "allowAgentMentions": True,
            "maxAgentHandoffs": 12,
            "agentHandoffWindowSeconds": 900,
        },
    ]
    monkeypatch.setattr(
        zulip_paperclip,
        "paperclip_owner",
        lambda _o, _e, _p, **_k: lambda _path: endpoints,
    )
    checks = {c.component: c for c in zulip_paperclip.doctor_paperclip_zulip(cfg)}
    assert checks["zulip:lead"].ok is False
    assert expected_msg in checks["zulip:lead"].detail
    assert checks["zulip:rev"].ok is True
