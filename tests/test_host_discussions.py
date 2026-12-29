"""Tests for host YAML parsing, rendering, plan, and doctor for discussions."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from control_plane.host.cli import _plan_payload, run_doctor
from control_plane.host.config import load
from control_plane.host.discussions.config import MODERATOR_PLUGIN_DIR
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
    assert MODERATOR_PLUGIN_DIR.is_dir()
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


def test_discussions_cli_load_manifest_and_read_secret_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import argparse

    from control_plane.host.discussions.cli import _load_manifest, _read_secret

    monkeypatch.setenv("API_SERVER_KEY", "ambient-secret")
    assert _read_secret(None, "API_SERVER_KEY") == "ambient-secret"
    assert _read_secret(str(tmp_path / "missing.env"), "API_SERVER_KEY") == ""
    empty_env = _write_env(tmp_path / "empty.env", "OTHER_KEY=1\n")
    assert _read_secret(str(empty_env), "API_SERVER_KEY") == ""

    (tmp_path / "disabled").mkdir()
    disabled_cfg = _write_host_yaml(tmp_path / "disabled")
    with pytest.raises(ValueError, match=r"zulip\.discussions\.enabled"):
        _load_manifest(argparse.Namespace(config=disabled_cfg, runtime=None))

    (tmp_path / "enabled").mkdir()
    enabled_cfg = _write_host_yaml(
        tmp_path / "enabled",
        """  discussions:
    enabled: true
    moderator_model: fast-mod
    streams: [fresh-stream]
    allowed_users: [owner@example.com]
""",
    )
    stale_path = tmp_path / "enabled" / "state" / "discussions" / "runtime.json"
    stale_path.parent.mkdir(parents=True, exist_ok=True)
    stale_path.write_text(
        json.dumps({"streams": ["stale-stream"], "human_emails": []}), encoding="utf-8"
    )
    manifest = _load_manifest(argparse.Namespace(config=enabled_cfg, runtime=None))
    assert manifest["streams"] == ["fresh-stream"]
    assert manifest["human_emails"] == ["owner@example.com"]


def test_discussions_cli_fails_closed_on_missing_moderator_env_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import argparse

    from control_plane.host.discussions.cli import (
        _build_runner,
        _cmd_replay,
        _resolve_moderator_key,
    )

    monkeypatch.setenv("API_SERVER_KEY", "ambient-should-not-be-used")
    assert (
        _resolve_moderator_key(None, "API_SERVER_KEY") == "ambient-should-not-be-used"
    )
    missing = tmp_path / "missing-mod.env"
    with pytest.raises(ValueError, match="missing moderator credential"):
        _resolve_moderator_key(str(missing), "API_SERVER_KEY")

    cfg = _write_host_yaml(
        tmp_path,
        """  discussions:
    enabled: true
    moderator_model: fast-mod
    streams: [strategy]
    allowed_users: [owner@example.com]
""",
    )
    config = load(cfg)
    manifest = json.loads(
        Path(
            render_all(config, systemd_dir=tmp_path / "units")["discussions_runtime"]
        ).read_text(encoding="utf-8")
    )
    manifest["moderator"]["env_file"] = str(missing)
    for row in manifest["participants"]:
        _write_env(Path(row["hermes_env_file"]), "API_SERVER_KEY=k-hermes\n")
    with pytest.raises(ValueError, match="missing moderator credential"):
        _build_runner(manifest)

    rt_file = tmp_path / "runtime.json"
    rt_file.write_text(json.dumps(manifest), encoding="utf-8")
    with pytest.raises(ValueError, match="missing moderator credential"):
        _cmd_replay(
            argparse.Namespace(
                config=cfg,
                runtime=rt_file,
                discussion_id="disc-1",
                moderator_url=None,
                moderator_model=None,
                moderator_key_env=None,
            )
        )


def test_cmd_replay_key_env_and_alternate_url_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import argparse
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    from control_plane.discussions.store import DiscussionStore
    from control_plane.host.discussions.cli import _cmd_replay

    seen_auth: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: object) -> None:
            return

        def do_POST(self) -> None:
            seen_auth.append(self.headers.get("Authorization", ""))
            raw = json.dumps(
                {
                    "choices": [
                        {
                            "message": {
                                "content": json.dumps(
                                    {
                                        "action": "next_speaker",
                                        "speaker_ranking": ["lead", "arch"],
                                        "private_nudge": "n",
                                        "visible_steering": None,
                                        "reasoning": "r",
                                    }
                                )
                            }
                        }
                    ]
                }
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        cfg = _write_host_yaml(
            tmp_path,
            """  discussions:
    enabled: true
    moderator_model: fast-mod
    streams: [strategy]
    allowed_users: [owner@example.com]
""",
        )
        config = load(cfg)
        rt_path = Path(
            render_all(config, systemd_dir=tmp_path / "units")["discussions_runtime"]
        )
        manifest = json.loads(rt_path.read_text(encoding="utf-8"))
        store = DiscussionStore(Path(manifest["state_dir"]))
        store.append_turn_log(
            "d1",
            {
                "event": "moderator_decision",
                "request": {
                    "stream": "strategy",
                    "topic": "T",
                    "opening_prompt": "P",
                    "spec": {
                        "mode": "explore",
                        "participants": ["lead", "arch"],
                        "min_rounds": 1,
                        "max_turns": 4,
                        "round_one_timeout_seconds": 10,
                        "synthesizer": "lead",
                        "issue_ref": None,
                    },
                    "participants": [
                        {
                            "id": "lead",
                            "name": "Miriam",
                            "role": "lead",
                            "zulip_email": "l@x",
                        },
                        {
                            "id": "arch",
                            "name": "Gideon",
                            "role": "architecture",
                            "zulip_email": "a@x",
                        },
                    ],
                    "transcript": [],
                    "completed_rounds": 1,
                    "completed_turns": 2,
                    "last_speaker": "lead",
                },
                "enforced_decision": {
                    "action": "next_speaker",
                    "speaker_ranking": ["arch", "lead"],
                },
            },
        )
        # Explicit --moderator-key-env missing in os.environ fails closed.
        monkeypatch.delenv("ALT_MOD_KEY", raising=False)
        with pytest.raises(ValueError, match="ALT_MOD_KEY"):
            _cmd_replay(
                argparse.Namespace(
                    config=cfg,
                    runtime=rt_path,
                    discussion_id="d1",
                    moderator_url=None,
                    moderator_model=None,
                    moderator_key_env="ALT_MOD_KEY",
                )
            )
        # --moderator-url without --moderator-key-env must NOT send live API_SERVER_KEY.
        monkeypatch.setenv("API_SERVER_KEY", "live-host-key")
        assert (
            _cmd_replay(
                argparse.Namespace(
                    config=cfg,
                    runtime=rt_path,
                    discussion_id="d1",
                    moderator_url=f"http://127.0.0.1:{port}",
                    moderator_model="alt-model",
                    moderator_key_env=None,
                )
            )
            == 0
        )
        assert seen_auth == [""]
    finally:
        server.shutdown()


def test_doctor_discussions_rejects_http_200_html_login_page(tmp_path: Path) -> None:
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    from control_plane.host.discussions.health import doctor_discussions

    payloads = [
        ("text/html", "<html><body>SSO Login</body></html>"),
        ("application/json", json.dumps({"result": "success", "msg": ""})),
    ]

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: object) -> None:
            return

        def do_GET(self) -> None:
            ctype, body = payloads.pop(0)
            raw = body.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        cfg = _write_host_yaml(
            tmp_path,
            f"""  discussions:
    enabled: true
    moderator_model: fast-mod
    zulip_api_url: http://127.0.0.1:{port}
    streams: [strategy]
""",
        )
        config = load(cfg)
        first = next(c for c in doctor_discussions(config) if "zulip api" in c.check)
        assert not first.ok
        assert "non-JSON" in first.detail
        second = next(c for c in doctor_discussions(config) if "zulip api" in c.check)
        assert second.ok
    finally:
        server.shutdown()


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
