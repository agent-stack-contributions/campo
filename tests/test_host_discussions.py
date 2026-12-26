"""Tests for host YAML parsing, rendering, plan, and doctor for discussions."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from control_plane.host.cli import _plan_payload, run_doctor
from control_plane.host.config import load
from control_plane.host.render import render_all


def _write_env(path: Path, content: str) -> Path:
    path.write_text(content, encoding="utf-8")
    os.chmod(path, 0o600)
    return path


def _write_host_yaml(tmp_path: Path, extra_zulip: str = "") -> Path:
    _write_env(tmp_path / "lead.env", "PAPERCLIP_API_KEY=pk-lead\n")
    _write_env(tmp_path / "arch.env", "PAPERCLIP_API_KEY=pk-arch\n")
    _write_env(tmp_path / "lead-zulip.env", "ZULIP_API_KEY=zk-lead-secret\n")
    _write_env(tmp_path / "arch-zulip.env", "ZULIP_API_KEY=zk-arch-secret\n")
    cfg = tmp_path / "host.yml"
    cfg.write_text(
        f"""
name: test-host
state_dir: {tmp_path / "state"}
models:
  fast-mod:
    provider: claude-subscription-directsdk-experimental
    name: claude-sonnet-5-6
    reasoning_effort: low
  strong-lead:
    provider: claude-subscription-directsdk-experimental
    name: claude-opus-5-6
    reasoning_effort: high
paperclip:
  port: 3100
  public_url: https://paperclip.example.com
  company_id: comp-1
hermes:
  runtime: container
  profiles:
    - id: lead
      name: Miriam
      role: lead
      port: 8642
      model: strong-lead
      env_file: {tmp_path / "lead.env"}
      paperclip:
        agent_id: agent-1
      zulip:
        email: lead@chat.example.com
        env_file: {tmp_path / "lead-zulip.env"}
    - id: arch
      name: Gideon
      role: architecture
      port: 8643
      model: fast-mod
      env_file: {tmp_path / "arch.env"}
      paperclip:
        agent_id: agent-2
      zulip:
        email: arch@chat.example.com
        env_file: {tmp_path / "arch-zulip.env"}
zulip:
  enabled: true
  ingress: paperclip
  url: https://chat.example.com
  proxy_upstream: http://zulip:80
{extra_zulip}
""",
        encoding="utf-8",
    )
    return cfg


def test_discussions_config_renders_unit_and_secret_free_manifest(
    tmp_path: Path,
) -> None:
    cfg = _write_host_yaml(
        tmp_path,
        """  discussions:
    enabled: true
    moderator_model: fast-mod
    zulip_api_url: http://127.0.0.1:8080
    streams: [strategy, website-studio]
    default_mode: handoff
    default_min_rounds: 2
    default_max_turns: 10
    hard_max_turns: 16
    round_one_timeout_seconds: 120
""",
    )
    config = load(cfg)
    assert config.zulip.discussions.enabled is True
    assert config.zulip.discussions.moderator_model == "fast-mod"

    rendered = render_all(config, systemd_dir=tmp_path / "units")
    assert rendered["discussions_units"] == ["campo-discussions-test-host.service"]
    runtime_path = Path(rendered["discussions_runtime"])
    assert runtime_path.is_file()
    raw_manifest = runtime_path.read_text(encoding="utf-8")
    assert "zk-lead-secret" not in raw_manifest
    assert "zk-arch-secret" not in raw_manifest
    manifest = json.loads(raw_manifest)
    assert manifest["zulip_host_header"] == "chat.example.com"
    assert manifest["moderator"]["backend_name"] == "hermes:arch"
    assert manifest["moderator"]["model"] == "claude-sonnet-5-6"

    plan = _plan_payload(config)
    assert plan["discussions"]["enabled"] is True
    assert plan["discussions"]["hard_max_turns"] == 16

    unit_text = (tmp_path / "units" / "campo-discussions-test-host.service").read_text(
        encoding="utf-8"
    )
    assert "control_plane.host.discussions_cli watch --runtime" in unit_text

    doctor_items = [
        item for item in run_doctor(config) if item.component == "discussions"
    ]
    assert any(item.check == "runtime manifest" and item.ok for item in doctor_items)


def test_discussions_rejects_unknown_moderator_model(tmp_path: Path) -> None:
    cfg = _write_host_yaml(
        tmp_path,
        """  discussions:
    enabled: true
    moderator_model: nonexistent
    streams: [strategy]
""",
    )
    with pytest.raises(ValueError, match="must name a key in models"):
        load(cfg)


def test_discussions_rejects_invalid_round_bounds(tmp_path: Path) -> None:
    cfg = _write_host_yaml(
        tmp_path,
        """  discussions:
    enabled: true
    moderator_model: fast-mod
    streams: [strategy]
    default_max_turns: 25
    hard_max_turns: 20
""",
    )
    with pytest.raises(ValueError, match="default_max_turns"):
        load(cfg)


def test_discussions_requires_streams_and_supports_allowed_users_and_paperclip_env(
    tmp_path: Path,
) -> None:
    no_streams = _write_host_yaml(
        tmp_path,
        """  discussions:
    enabled: true
    moderator_model: fast-mod
""",
    )
    with pytest.raises(ValueError, match="streams"):
        load(no_streams)

    pc_env = _write_env(
        tmp_path / "pc-owner.env",
        "PAPERCLIP_OWNER_EMAIL=owner@example.com\nPAPERCLIP_OWNER_PASSWORD=secret-fixture\n",
    )
    cfg = _write_host_yaml(
        tmp_path,
        f"""  discussions:
    enabled: true
    moderator_model: fast-mod
    streams: [strategy]
    allowed_users: [Stefan@Example.com]
    paperclip_env_file: {pc_env}
""",
    )
    config = load(cfg)
    assert config.zulip.discussions.allowed_users == ("stefan@example.com",)
    rendered = render_all(config, systemd_dir=tmp_path / "units")
    manifest = json.loads(
        Path(rendered["discussions_runtime"]).read_text(encoding="utf-8")
    )
    assert manifest["human_emails"] == ["stefan@example.com"]
    assert manifest["paperclip"]["env_file"] == str(pc_env)
    doctor_items = [
        item for item in run_doctor(config) if item.component == "discussions"
    ]
    assert any(
        item.check == "paperclip env (PAPERCLIP_OWNER_EMAIL)" and item.ok
        for item in doctor_items
    )
