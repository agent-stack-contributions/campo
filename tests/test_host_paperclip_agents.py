"""Unit tests for connected-host Paperclip agent metadata sync and routing checks."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import patch

from control_plane.host import paperclip_agents
from control_plane.host.config import load


def _write_host_yaml(
    tmp_path: Path,
    *,
    delivery_extra: str = "",
    profile_model_key: str = "codex-medium",
    agent_id: str | None = "agent-rahel",
    delivery_enabled: bool = True,
) -> Path:
    env_file = tmp_path / "delivery.env"
    env_file.write_text(
        "PAPERCLIP_OWNER_EMAIL=owner@example.com\nPAPERCLIP_OWNER_PASSWORD=secret-pw\n",
        encoding="utf-8",
    )
    env_file.chmod(0o600)
    agent_line = f'        agent_id: "{agent_id}"\n' if agent_id else ""
    delivery_block = (
        f"""delivery:
  enabled: true
  company_id: "comp-1"
  project_id: "proj-1"
  reviewer_pool: reviewer
  env_file: {env_file}
{delivery_extra}"""
        if delivery_enabled
        else "delivery:\n  enabled: false\n"
    )
    host_yml = tmp_path / "host.yml"
    host_yml.write_text(
        f"""name: test-host
state_dir: {tmp_path / "state"}

models:
  codex-medium:
    provider: openai-codex
    name: gpt-6.3-astra
    reasoning_effort: medium

default_model: codex-medium

paperclip:
  port: 3100
  public_url: https://paperclip.example.com
  company_id: "comp-1"

hermes:
  runtime: host
  profiles:
    - id: reviewer
      name: Rahel
      role: reviewer
      port: 8646
      model: {profile_model_key}
      paperclip:
{agent_line}        mcp_enabled: false

git_provider:
  kind: github
  repository: org/repo

{delivery_block}
""",
        encoding="utf-8",
    )
    return host_yml


def _fake_paperclip(
    initial_meta: dict[str, Any] | None,
) -> tuple[Any, list[tuple[str, str, Any]], dict[str, Any]]:
    state: dict[str, Any] = {"metadata": initial_meta}
    calls: list[tuple[str, str, Any]] = []

    def call(path: str, body: Any = None, method: str | None = None) -> Any:
        verb = method or ("POST" if body is not None else "GET")
        calls.append((verb, path, body))
        if verb == "GET":
            return {"id": "agent-rahel", "metadata": state["metadata"]}
        if verb == "PATCH":
            state["metadata"] = dict(body["metadata"])
            return {"id": "agent-rahel", "metadata": state["metadata"]}
        raise AssertionError(f"unexpected call: {verb} {path}")

    return call, calls, state


def test_sync_sets_default_routing_metadata_and_is_idempotent(tmp_path: Path) -> None:
    cfg = load(_write_host_yaml(tmp_path))
    call, calls, state = _fake_paperclip({"campoSeniority": "senior"})

    first = paperclip_agents.sync_paperclip_agent_metadata(cfg, call)
    assert first == [
        {
            "profile": "reviewer",
            "agent_id": "agent-rahel",
            "action": "updated",
            "model": "codex-medium",
        }
    ]
    assert state["metadata"] == {
        "campoSeniority": "senior",
        "campoRole": "reviewer",
        "campoIdentity": "reviewer",
        "campoModel": "codex-medium",
    }

    calls.clear()
    second = paperclip_agents.sync_paperclip_agent_metadata(cfg, call)
    assert second == [
        {
            "profile": "reviewer",
            "agent_id": "agent-rahel",
            "action": "unchanged",
            "model": "codex-medium",
        }
    ]
    assert [verb for verb, _, _ in calls] == ["GET"]


def test_sync_preserves_custom_identity_and_routing_alias(tmp_path: Path) -> None:
    routing_path = tmp_path / "routing.json"
    routing_path.write_text(
        json.dumps(
            {
                "pools": {"reviewer": {"models": ["codex"]}},
                "groups": {"codex": "openai-codex"},
            }
        ),
        encoding="utf-8",
    )
    cfg = load(
        _write_host_yaml(tmp_path, delivery_extra=f"  routing_file: {routing_path}\n")
    )
    call, _calls, state = _fake_paperclip(
        {
            "campoRole": "reviewer",
            "campoIdentity": "rahel",
            "campoSeniority": "senior",
            "campoModel": "codex",
        }
    )

    result = paperclip_agents.sync_paperclip_agent_metadata(cfg, call)
    assert result[0]["action"] == "unchanged"
    assert result[0]["model"] == "codex"
    assert state["metadata"]["campoIdentity"] == "rahel"
    assert state["metadata"]["campoModel"] == "codex"


def test_sync_prefers_profile_model_key_when_present_in_custom_routing(
    tmp_path: Path,
) -> None:
    routing_path = tmp_path / "routing.json"
    routing_path.write_text(
        json.dumps(
            {
                "pools": {"reviewer": {"models": ["codex-medium"]}},
                "groups": {"codex-medium": "openai-codex"},
            }
        ),
        encoding="utf-8",
    )
    cfg = load(
        _write_host_yaml(tmp_path, delivery_extra=f"  routing_file: {routing_path}\n")
    )
    call, _calls, state = _fake_paperclip({"campoModel": "legacy-model"})

    result = paperclip_agents.sync_paperclip_agent_metadata(cfg, call)
    assert result[0]["action"] == "updated"
    assert state["metadata"]["campoModel"] == "codex-medium"


def test_sync_if_configured_skips_when_disabled_or_missing_creds(
    tmp_path: Path,
) -> None:
    disabled_cfg = load(_write_host_yaml(tmp_path, delivery_enabled=False))
    with patch.object(paperclip_agents, "paperclip_owner") as mock_owner:
        assert (
            paperclip_agents.sync_host_paperclip_agents_if_configured(disabled_cfg)
            == []
        )
        mock_owner.assert_not_called()

    cfg = load(_write_host_yaml(tmp_path))
    with (
        patch.object(paperclip_agents, "resolve_owner_credentials", return_value=None),
        patch.object(paperclip_agents, "paperclip_owner") as mock_owner,
    ):
        assert paperclip_agents.sync_host_paperclip_agents_if_configured(cfg) == []
        mock_owner.assert_not_called()


def test_sync_if_configured_uses_loopback_origin_with_public_origin(
    tmp_path: Path,
) -> None:
    cfg = load(_write_host_yaml(tmp_path))
    call, _calls, _state = _fake_paperclip({})
    with patch.object(
        paperclip_agents, "paperclip_owner", return_value=call
    ) as mock_owner:
        synced = paperclip_agents.sync_host_paperclip_agents_if_configured(cfg)
    mock_owner.assert_called_once_with(
        "http://127.0.0.1:3100",
        "owner@example.com",
        "secret-pw",
        public_origin="https://paperclip.example.com",
    )
    assert len(synced) == 1
    assert synced[0]["action"] == "updated"


def test_doctor_routing_groups_checks_empty_missing_valid_and_invalid(
    tmp_path: Path,
) -> None:
    routing_path = tmp_path / "routing.json"
    cfg = load(
        _write_host_yaml(tmp_path, delivery_extra=f"  routing_file: {routing_path}\n")
    )
    assert paperclip_agents.doctor_routing_groups(cfg) == []

    routing_path.write_text(
        json.dumps({"pools": {"reviewer": {"models": ["codex"]}}, "groups": {}}),
        encoding="utf-8",
    )
    checks = paperclip_agents.doctor_routing_groups(cfg)
    assert len(checks) == 1
    assert not checks[0].ok
    assert "reviewer:codex" in checks[0].detail

    routing_path.write_text(
        json.dumps(
            {
                "pools": {"reviewer": {"models": ["codex"]}},
                "groups": {"codex": "   "},
            }
        ),
        encoding="utf-8",
    )
    checks = paperclip_agents.doctor_routing_groups(cfg)
    assert len(checks) == 1
    assert not checks[0].ok

    routing_path.write_text(
        json.dumps(
            {
                "pools": {"reviewer": {"models": ["codex"]}},
                "groups": {"codex": "openai-codex"},
            }
        ),
        encoding="utf-8",
    )
    checks = paperclip_agents.doctor_routing_groups(cfg)
    assert len(checks) == 1
    assert checks[0].ok

    routing_path.write_text("{not-json", encoding="utf-8")
    checks = paperclip_agents.doctor_routing_groups(cfg)
    assert len(checks) == 1
    assert not checks[0].ok
