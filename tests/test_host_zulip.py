"""Tests for shared Zulip configuration and connected-host Zulip integration."""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any

import pytest
import yaml

from control_plane.chat.zulip import QUIET_ZULIP_DISPLAY, apply_zulip_config
from control_plane.host import cli, config, render, zulip
from control_plane.sandbox import board_chat

REPO_ROOT = Path(__file__).resolve().parents[1]


def _write_yaml(path: Path, data: dict[str, Any]) -> Path:
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    return path


def _host_with_zulip(
    tmp_path: Path,
    *,
    runtime: str = "host",
    ingress: str = "hermes",
    allow_agent_mentions: bool = True,
) -> dict[str, Any]:
    return {
        "name": "dev-vm",
        "state_dir": str(tmp_path / "state"),
        "zulip": {
            "enabled": True,
            "ingress": ingress,
            "url": "https://zulip.example.internal/",
            "streams": ["engineering", "architecture"],
            "allowed_users": ["stefan@example.com"],
            "chatmode": "oncall",
            "dm_policy": "allowlist",
            "allow_agent_mentions": allow_agent_mentions,
        },
        "hermes": {
            "runtime": runtime,
            "executable": "hermes",
            "profiles": [
                {
                    "id": "lead",
                    "name": "Lead Engineer",
                    "role": "lead",
                    "port": 8642,
                    "model": {"provider": "openai-codex", "name": "gpt-5.4"},
                    "env_file": "lead.env",
                    "zulip": {
                        "email": "lead-bot@zulip.example.internal",
                        "home_channel": "engineering",
                    },
                },
                {
                    "id": "reviewer",
                    "name": "Reviewer",
                    "role": "reviewer",
                    "port": 8643,
                    "model": {
                        "provider": "claude-subscription",
                        "name": "claude-opus-4-6",
                    },
                    "env_file": "reviewer.env",
                    "zulip": {
                        "email": "reviewer-bot@zulip.example.internal",
                        "streams": ["architecture"],
                    },
                },
                {
                    "id": "worker",
                    "name": "Background Worker",
                    "role": "engineer",
                    "port": 8644,
                    "model": {"provider": "openai-codex", "name": "gpt-5.4"},
                },
            ],
        },
    }


def test_shared_board_chat_reexport_and_apply_zulip_config() -> None:
    assert board_chat.QUIET_ZULIP_DISPLAY == QUIET_ZULIP_DISPLAY
    cfg: dict[str, Any] = {"plugins": {"enabled": ["memory"]}, "display": {}}
    apply_zulip_config(cfg)
    assert cfg["plugins"]["enabled"] == ["memory", "zulip"]
    assert cfg["gateway"]["platforms"]["zulip"]["enabled"] is True
    assert cfg["display"]["platforms"]["zulip"] == QUIET_ZULIP_DISPLAY


def test_host_zulip_renders_host_systemd_and_container_compose(
    tmp_path: Path,
) -> None:
    raw = _host_with_zulip(tmp_path, runtime="host", allow_agent_mentions=True)
    cfg = config.load(_write_yaml(tmp_path / "host.yml", raw))
    rendered = render.render_all(
        cfg, systemd_dir=tmp_path / "systemd", repo_root=REPO_ROOT
    )

    lead_cfg = yaml.safe_load(
        (cfg.state_dir / "hermes" / "lead" / "config.yaml").read_text(encoding="utf-8")
    )
    assert lead_cfg["plugins"]["enabled"] == ["zulip"]
    assert lead_cfg["display"]["platforms"]["zulip"] == QUIET_ZULIP_DISPLAY

    worker_cfg = yaml.safe_load(
        (cfg.state_dir / "hermes" / "worker" / "config.yaml").read_text(
            encoding="utf-8"
        )
    )
    assert "plugins" not in worker_cfg

    lead_unit = (tmp_path / "systemd" / rendered["systemd_units"][0]).read_text(
        encoding="utf-8"
    )
    assert "ZULIP_SITE=https://zulip.example.internal" in lead_unit
    assert "ZULIP_EMAIL=lead-bot@zulip.example.internal" in lead_unit
    assert "ZULIP_STREAMS=engineering,architecture" in lead_unit
    assert (
        "ZULIP_GROUP_ALLOW_FROM=stefan@example.com,reviewer-bot@zulip.example.internal"
        in lead_unit
    )
    assert "ZULIP_ALLOWED_USERS=stefan@example.com" in lead_unit
    assert "ZULIP_REQUIRE_MENTION=true" in lead_unit
    assert "ZULIP_HOME_CHANNEL=engineering" in lead_unit

    worker_unit = (tmp_path / "systemd" / rendered["systemd_units"][2]).read_text(
        encoding="utf-8"
    )
    assert "ZULIP_SITE=https://zulip.example.internal" in worker_unit
    assert "ZULIP_EMAIL" not in worker_unit

    # Container mode and allow_agent_mentions=False omit sibling bots from allowlist.
    raw_container = _host_with_zulip(
        tmp_path, runtime="container", allow_agent_mentions=False
    )
    cfg_container = config.load(_write_yaml(tmp_path / "container.yml", raw_container))
    rendered_c = render.render_all(cfg_container, repo_root=REPO_ROOT)
    compose = yaml.safe_load(
        Path(rendered_c["hermes_compose"]).read_text(encoding="utf-8")
    )
    rev_env = compose["services"]["hermes-reviewer"]["environment"]
    assert rev_env["ZULIP_STREAMS"] == "architecture"
    assert rev_env["ZULIP_GROUP_ALLOW_FROM"] == "stefan@example.com"

    # Per-profile allow_agent_mentions: false under `ingress: hermes` omits peer bots.
    raw_override = _host_with_zulip(
        tmp_path, runtime="container", allow_agent_mentions=True
    )
    raw_override["hermes"]["profiles"][1]["zulip"]["allow_agent_mentions"] = False
    cfg_override = config.load(_write_yaml(tmp_path / "override.yml", raw_override))
    rendered_o = render.render_all(cfg_override, repo_root=REPO_ROOT)
    compose_o = yaml.safe_load(
        Path(rendered_o["hermes_compose"]).read_text(encoding="utf-8")
    )
    assert (
        compose_o["services"]["hermes-reviewer"]["environment"][
            "ZULIP_GROUP_ALLOW_FROM"
        ]
        == "stefan@example.com"
    )
    assert (
        "reviewer-bot@zulip.example.internal"
        in compose_o["services"]["hermes-lead"]["environment"]["ZULIP_GROUP_ALLOW_FROM"]
    )


@pytest.mark.parametrize(
    ("mutator", "match"),
    [
        (
            lambda d: d["hermes"]["profiles"][0]["zulip"].update(api_key="secret"),
            "api_key is not allowed",
        ),
        (
            lambda d: d["hermes"]["profiles"][1]["zulip"].update(
                email="lead-bot@zulip.example.internal"
            ),
            "duplicate hermes profile zulip email",
        ),
        (
            lambda d: d.update(zulip={"enabled": False}),
            "top-level zulip.enabled is false",
        ),
        (
            lambda d: d["zulip"].update(chatmode="whisper"),
            "zulip.chatmode must be one of",
        ),
        (
            lambda d: d["zulip"].update(proxy_upstream="http://zulip:80"),
            "proxy_upstream is only supported when zulip.ingress is paperclip",
        ),
    ],
)
def test_host_zulip_validation_rejects_bad_configs(
    tmp_path: Path, mutator: Any, match: str
) -> None:
    raw = _host_with_zulip(tmp_path)
    mutator(raw)
    with pytest.raises(ValueError, match=match):
        config.load(_write_yaml(tmp_path / "bad.yml", raw))


def test_host_doctor_checks_zulip_plugin_and_env_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    raw = _host_with_zulip(tmp_path, runtime="host")
    cfg = config.load(_write_yaml(tmp_path / "doctor.yml", raw))
    render.render_all(cfg, systemd_dir=tmp_path / "systemd", repo_root=REPO_ROOT)

    monkeypatch.setattr(shutil, "which", lambda _exe: "/usr/bin/true")
    monkeypatch.setattr(cli, "_http_health", lambda _url: (True, "ok"))
    monkeypatch.setattr(cli, "_tcp_open", lambda _host, _port: True)

    before = {c.component: c for c in cli.run_doctor(cfg)}
    assert before["zulip:lead"].ok is False
    assert before["zulip:lead:env"].ok is False

    (cfg.state_dir / "hermes" / "lead" / "plugins" / "platforms" / "zulip").mkdir(
        parents=True
    )
    (tmp_path / "lead.env").write_text("ZULIP_API_KEY=dummy\n", encoding="utf-8")
    (cfg.state_dir / "hermes" / "reviewer" / "plugins" / "platforms" / "zulip").mkdir(
        parents=True
    )
    (tmp_path / "reviewer.env").write_text("ZULIP_API_KEY=dummy\n", encoding="utf-8")

    after = {c.component: c for c in cli.run_doctor(cfg)}
    assert after["zulip:lead"].ok is True
    assert after["zulip:lead:env"].ok is True
    assert after["zulip:reviewer"].ok is True


def test_host_zulip_defaults_to_paperclip_ingress_and_disables_hermes_plugin(
    tmp_path: Path,
) -> None:
    def _paperclip_raw(runtime: str) -> dict[str, Any]:
        raw = _host_with_zulip(tmp_path, runtime=runtime, ingress="paperclip")
        for key in ("streams", "allowed_users", "allow_agent_mentions", "home_channel"):
            raw["zulip"].pop(key, None)
        for prof in raw["hermes"]["profiles"]:
            pz = prof.get("zulip")
            if isinstance(pz, dict):
                for key in ("streams", "allowed_users", "home_channel"):
                    pz.pop(key, None)
        raw["paperclip"] = {"port": 3100, "company_id": "company-1"}
        raw["hermes"]["profiles"][0]["paperclip"] = {"agent_id": "agent-lead"}
        raw["hermes"]["profiles"][0]["zulip"]["env_file"] = "lead-zulip.env"
        raw["hermes"]["profiles"][1]["paperclip"] = {"agent_id": "agent-rev"}
        return raw

    raw = _paperclip_raw("host")
    del raw["zulip"]["ingress"]

    cfg = config.load(_write_yaml(tmp_path / "paperclip-ingress.yml", raw))
    assert cfg.zulip.ingress == "paperclip"

    rendered = render.render_all(
        cfg, systemd_dir=tmp_path / "systemd", repo_root=REPO_ROOT
    )
    lead_cfg = yaml.safe_load(
        (cfg.state_dir / "hermes" / "lead" / "config.yaml").read_text(encoding="utf-8")
    )
    assert "plugins" not in lead_cfg
    assert "zulip" not in lead_cfg.get("display", {}).get("platforms", {})

    lead_unit = (tmp_path / "systemd" / rendered["systemd_units"][0]).read_text(
        encoding="utf-8"
    )
    assert "ZULIP_" not in lead_unit
    assert "lead.env" in lead_unit
    assert "lead-zulip.env" not in lead_unit

    # Container mode also omits ZULIP_* env vars, Zulip plugin, and host-only zulip.env_file.
    raw_c = _paperclip_raw("container")
    cfg_c = config.load(_write_yaml(tmp_path / "paperclip-c.yml", raw_c))
    rendered_c = render.render_all(cfg_c, repo_root=REPO_ROOT)
    compose = yaml.safe_load(
        Path(rendered_c["hermes_compose"]).read_text(encoding="utf-8")
    )
    lead_service = compose["services"]["hermes-lead"]
    for key in lead_service["environment"]:
        assert not key.startswith("ZULIP_")
    env_files_text = " ".join(str(p) for p in lead_service.get("env_file", []))
    assert "lead.env" in env_files_text
    assert "lead-zulip.env" not in env_files_text


def test_host_zulip_paperclip_ingress_requires_agent_and_company_ids(
    tmp_path: Path,
) -> None:
    raw = _host_with_zulip(tmp_path, ingress="paperclip")
    for key in ("streams", "allowed_users", "allow_agent_mentions", "home_channel"):
        raw["zulip"].pop(key, None)
    for prof in raw["hermes"]["profiles"]:
        pz = prof.get("zulip")
        if isinstance(pz, dict):
            for key in ("streams", "allowed_users", "home_channel"):
                pz.pop(key, None)
    with pytest.raises(ValueError, match=r"requires paperclip\.agent_id"):
        config.load(_write_yaml(tmp_path / "no-agent.yml", raw))

    raw["hermes"]["profiles"][0]["paperclip"] = {"agent_id": "agent-lead"}
    raw["hermes"]["profiles"][1]["paperclip"] = {"agent_id": "agent-rev"}
    with pytest.raises(ValueError, match=r"requires paperclip\.company_id"):
        config.load(_write_yaml(tmp_path / "no-company.yml", raw))


@pytest.mark.parametrize(
    ("mutator", "match"),
    [
        (
            lambda d: d["zulip"].update(streams=["engineering"]),
            r"zulip\.streams is only supported with zulip\.ingress: 'hermes'",
        ),
        (
            lambda d: d["zulip"].update(allowed_users=["owner@example.com"]),
            r"zulip\.allowed_users is only supported with zulip\.ingress: 'hermes'",
        ),
        (
            lambda d: d["zulip"].update(home_channel="engineering"),
            r"zulip\.home_channel is only supported with zulip\.ingress: 'hermes'",
        ),
        (
            lambda d: d["hermes"]["profiles"][0]["zulip"].update(
                streams=["engineering"]
            ),
            r"hermes profile 'lead' zulip\.streams is only supported with zulip\.ingress: 'hermes'",
        ),
        (
            lambda d: d["hermes"]["profiles"][0]["zulip"].update(
                allowed_users=["owner@example.com"]
            ),
            r"hermes profile 'lead' zulip\.allowed_users is only supported with zulip\.ingress: 'hermes'",
        ),
        (
            lambda d: d["hermes"]["profiles"][0]["zulip"].update(
                home_channel="engineering"
            ),
            r"hermes profile 'lead' zulip\.home_channel is only supported with zulip\.ingress: 'hermes'",
        ),
    ],
)
def test_host_zulip_paperclip_ingress_rejects_hermes_only_fields(
    tmp_path: Path, mutator: Any, match: str
) -> None:
    raw = _host_with_zulip(tmp_path, ingress="paperclip")
    for key in ("streams", "allowed_users", "allow_agent_mentions", "home_channel"):
        raw["zulip"].pop(key, None)
    for prof in raw["hermes"]["profiles"]:
        pz = prof.get("zulip")
        if isinstance(pz, dict):
            for key in ("streams", "allowed_users", "home_channel"):
                pz.pop(key, None)
    raw["paperclip"] = {"port": 3100, "company_id": "company-1"}
    raw["hermes"]["profiles"][0]["paperclip"] = {"agent_id": "agent-lead"}
    raw["hermes"]["profiles"][1]["paperclip"] = {"agent_id": "agent-rev"}
    mutator(raw)
    with pytest.raises(ValueError, match=match):
        config.load(_write_yaml(tmp_path / "bad-paperclip-zulip.yml", raw))


def test_host_zulip_env_file_credential_boundary_validation(tmp_path: Path) -> None:
    def _paperclip_raw() -> dict[str, Any]:
        raw = _host_with_zulip(tmp_path, ingress="paperclip")
        for key in ("streams", "allowed_users", "allow_agent_mentions", "home_channel"):
            raw["zulip"].pop(key, None)
        for prof in raw["hermes"]["profiles"]:
            pz = prof.get("zulip")
            if isinstance(pz, dict):
                for key in ("streams", "allowed_users", "home_channel"):
                    pz.pop(key, None)
        raw["paperclip"] = {"port": 3100, "company_id": "company-1"}
        raw["hermes"]["profiles"][0]["paperclip"] = {"agent_id": "agent-lead"}
        raw["hermes"]["profiles"][1]["paperclip"] = {"agent_id": "agent-rev"}
        return raw

    # Rejects reusing own runtime env_file.
    own = _paperclip_raw()
    own["hermes"]["profiles"][0]["zulip"]["env_file"] = "lead.env"
    with pytest.raises(ValueError, match="separate host-only file"):
        config.load(_write_yaml(tmp_path / "same-env.yml", own))

    # Rejects reusing another profile's runtime env_file.
    peer = _paperclip_raw()
    peer["hermes"]["profiles"][0]["zulip"]["env_file"] = "reviewer.env"
    with pytest.raises(ValueError, match="separate host-only file"):
        config.load(_write_yaml(tmp_path / "peer-env.yml", peer))

    # Rejects zulip.env_file under legacy `ingress: hermes`.
    hermes_raw = _host_with_zulip(tmp_path, ingress="hermes")
    hermes_raw["hermes"]["profiles"][0]["zulip"]["env_file"] = "lead-zulip.env"
    with pytest.raises(
        ValueError,
        match=r"zulip\.env_file is only supported with zulip\.ingress: 'paperclip'",
    ):
        config.load(_write_yaml(tmp_path / "hermes-zulip-env.yml", hermes_raw))


def test_host_zulip_paperclip_agent_mentions_defaults_overrides_and_bounds(
    tmp_path: Path,
) -> None:
    def _paperclip_raw() -> dict[str, Any]:
        raw = _host_with_zulip(tmp_path, ingress="paperclip")
        for key in ("streams", "allowed_users", "allow_agent_mentions", "home_channel"):
            raw["zulip"].pop(key, None)
        for prof in raw["hermes"]["profiles"]:
            pz = prof.get("zulip")
            if isinstance(pz, dict):
                for key in ("streams", "allowed_users", "home_channel"):
                    pz.pop(key, None)
        raw["paperclip"] = {"port": 3100, "company_id": "company-1"}
        raw["hermes"]["profiles"][0]["paperclip"] = {"agent_id": "agent-lead"}
        raw["hermes"]["profiles"][1]["paperclip"] = {"agent_id": "agent-rev"}
        return raw

    # Default when omitted under `ingress: paperclip` is True, 12, 900s (15m).
    default_cfg = config.load(
        _write_yaml(tmp_path / "pc-default.yml", _paperclip_raw())
    )
    lead_pz = default_cfg.hermes.profiles[0].zulip
    assert lead_pz is not None
    assert zulip.resolve_paperclip_agent_mentions(default_cfg.zulip, lead_pz) == (
        True,
        12,
        900,
    )

    # Host values apply and profile overrides take precedence.
    custom = _paperclip_raw()
    custom["zulip"]["allow_agent_mentions"] = False
    custom["zulip"]["max_agent_handoffs"] = 6
    custom["zulip"]["agent_handoff_window_minutes"] = 30
    custom["hermes"]["profiles"][1]["zulip"]["allow_agent_mentions"] = True
    custom["hermes"]["profiles"][1]["zulip"]["max_agent_handoffs"] = 20
    custom["hermes"]["profiles"][1]["zulip"]["agent_handoff_window_minutes"] = 60
    custom_cfg = config.load(_write_yaml(tmp_path / "pc-custom.yml", custom))
    c_lead = custom_cfg.hermes.profiles[0].zulip
    c_rev = custom_cfg.hermes.profiles[1].zulip
    assert c_lead is not None
    assert c_rev is not None
    assert zulip.resolve_paperclip_agent_mentions(custom_cfg.zulip, c_lead) == (
        False,
        6,
        1800,
    )
    assert zulip.resolve_paperclip_agent_mentions(custom_cfg.zulip, c_rev) == (
        True,
        20,
        3600,
    )

    # Invalid handoff limits and windows raise ValueError (including bools and strings).
    for field_name, bad_val in [
        ("max_agent_handoffs", 0),
        ("max_agent_handoffs", 101),
        ("max_agent_handoffs", True),
        ("max_agent_handoffs", "12"),
        ("agent_handoff_window_minutes", 0),
        ("agent_handoff_window_minutes", 1441),
        ("agent_handoff_window_minutes", False),
    ]:
        bad = _paperclip_raw()
        bad["zulip"][field_name] = bad_val
        with pytest.raises(ValueError, match="integer between"):
            config.load(_write_yaml(tmp_path / "pc-bad-bound.yml", bad))

    # Rolling-window knobs are rejected under legacy `ingress: hermes`.
    for scope, field_name in [
        ("host", "max_agent_handoffs"),
        ("host", "agent_handoff_window_minutes"),
        ("profile", "max_agent_handoffs"),
        ("profile", "agent_handoff_window_minutes"),
    ]:
        h_bad = _host_with_zulip(tmp_path, ingress="hermes")
        if scope == "host":
            h_bad["zulip"][field_name] = 5
        else:
            h_bad["hermes"]["profiles"][0]["zulip"][field_name] = 5
        with pytest.raises(
            ValueError, match="only supported with zulip\\.ingress: 'paperclip'"
        ):
            config.load(_write_yaml(tmp_path / "hermes-bad-handoff.yml", h_bad))
