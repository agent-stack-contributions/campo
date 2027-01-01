"""Tests for connected-host delivery defaults, generated routing, and linger checks."""

from __future__ import annotations

import json
import shutil
import stat
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml

from control_plane.delivery import pool, reconcile
from control_plane.host import cli, config, delivery, render
from control_plane.routing import allowance, readings, router

REPO_ROOT = Path(__file__).resolve().parents[1]


def _write_yaml(path: Path, data: dict[str, Any]) -> Path:
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    return path


def _base_host(tmp_path: Path, *, with_token_file: bool = False) -> dict[str, Any]:
    gp: dict[str, Any] = {
        "kind": "github",
        "repository": "acme/service",
    }
    if with_token_file:
        token_file = tmp_path / "github.token"
        token_file.write_text("ghp_fixture\n", encoding="utf-8")
        token_file.chmod(0o600)
        gp["token_file"] = str(token_file)
    else:
        gp["token_env"] = "GITHUB_TOKEN"  # noqa: S105 -- env var name
    return {
        "name": "team-vm",
        "state_dir": str(tmp_path / "state"),
        "paperclip": {
            "port": 3100,
            "public_url": "http://127.0.0.1:3100",
            "company_id": "co-1",
            "project_id": "proj-1",
        },
        "hermes": {
            "runtime": "container",
            "profiles": [
                {
                    "id": "lead",
                    "name": "Lead",
                    "role": "lead",
                    "port": 8642,
                    "model": {"provider": "openai-codex", "name": "gpt-5.4"},
                },
                {
                    "id": "reviewer",
                    "name": "Reviewer",
                    "role": "reviewer",
                    "port": 8643,
                    "model": {
                        "provider": "claude-subscription-directsdk-experimental",
                        "name": "claude-opus-4-6",
                    },
                },
            ],
        },
        "git_provider": gp,
    }


def _fake_paperclip(role: str) -> Any:
    agents = [
        {
            "id": "agent-1",
            "status": "idle",
            "lifecycleState": "active",
            "metadata": {
                "campoRole": role,
                "campoIdentity": "rahel",
                "campoSeniority": "senior",
                "campoModel": "gpt-5.4",
            },
        }
    ]

    def _call(path: str, _body: Any = None, _method: str | None = None) -> Any:
        if path.endswith("/agents"):
            return agents
        return []

    return _call


def test_delivery_auto_enables_and_disabled_ignores_empty_placeholders(
    tmp_path: Path,
) -> None:
    cfg = config.load(_write_yaml(tmp_path / "host.yml", _base_host(tmp_path)))
    assert cfg.delivery.enabled is True
    assert cfg.delivery.company_id == "co-1"
    assert cfg.delivery.project_id == "proj-1"
    assert cfg.delivery.reviewer_pool == "reviewer"

    opt_out = _base_host(tmp_path)
    opt_out["delivery"] = {"enabled": False, "company_id": "", "project_id": ""}
    cfg_off = config.load(_write_yaml(tmp_path / "off.yml", opt_out))
    assert cfg_off.delivery.enabled is False

    no_project = _base_host(tmp_path)
    del no_project["paperclip"]["project_id"]
    cfg_no_proj = config.load(_write_yaml(tmp_path / "noproj.yml", no_project))
    assert cfg_no_proj.delivery.enabled is False


@pytest.mark.parametrize("opt_out", [False, True])
def test_fresh_apply_starts_the_default_review_timer_unless_opted_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, opt_out: bool
) -> None:
    raw = _base_host(tmp_path, with_token_file=True)
    if opt_out:
        raw["delivery"] = {"enabled": False}
    cfg = config.load(_write_yaml(tmp_path / "host.yml", raw))
    units = tmp_path / "units"
    rendered = render.render_all(cfg, systemd_dir=units, repo_root=REPO_ROOT)
    commands: list[list[str]] = []

    def record(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        commands.append(argv)
        return subprocess.CompletedProcess(argv, 0, stdout="Linger=no\n", stderr="")

    monkeypatch.setattr(shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(subprocess, "run", record)
    cli._apply_live(cfg, rendered)  # pylint: disable=protected-access

    timer = units / "campo-delivery-team-vm.timer"
    service = units / "campo-delivery-team-vm.service"
    routing = delivery.default_routing_path(cfg)
    starts = [
        cmd[-1]
        for cmd in commands
        if "enable" in cmd and cmd[-1].startswith("campo-delivery-")
    ]
    assert not any("enable-linger" in cmd for cmd in commands)
    if opt_out:
        assert not starts
        assert not any(path.exists() for path in (timer, service, routing))
        return

    assert starts == [timer.name]
    assert ["/usr/bin/systemctl", "--user", "enable", "--now", timer.name] in commands
    lines = timer.read_text(encoding="utf-8").splitlines()
    assert "OnUnitActiveSec=2min" in lines
    assert f"Unit={service.name}" in lines
    command = service.read_text(encoding="utf-8")
    assert "--reviewer-pool reviewer" in command
    assert f"--routing {routing}" in command
    assert reconcile.load_routing(str(routing))["enabled"] is True


def test_render_generates_valid_routing_and_works_with_pool_and_router(
    tmp_path: Path,
) -> None:
    cfg = config.load(
        _write_yaml(tmp_path / "host.yml", _base_host(tmp_path, with_token_file=True))
    )
    unit_dir = tmp_path / "units"
    rendered = render.render_all(cfg, systemd_dir=unit_dir, repo_root=REPO_ROOT)

    routing_path = Path(rendered["delivery_routing_file"])
    assert routing_path == delivery.default_routing_path(cfg)
    assert routing_path.is_file()
    assert stat.S_IMODE(routing_path.stat().st_mode) == 0o600

    loaded = reconcile.load_routing(str(routing_path))
    assert loaded["enabled"] is True
    assert json.loads(routing_path.read_text(encoding="utf-8")) == loaded

    now = datetime(2026, 12, 24, 12, 0, tzinfo=UTC)
    facts = router.gather(
        _fake_paperclip("reviewer"), router.Place("co-1"), loaded, now
    )
    assert len(facts.members["reviewer"]) == 1
    roster = pool.build(_fake_paperclip("reviewer"), "co-1", loaded, "reviewer", now)
    assert roster.ranked == ("agent-1",)

    svc_text = (unit_dir / "campo-delivery-team-vm.service").read_text(encoding="utf-8")
    assert f"--routing {routing_path}" in svc_text
    assert f"--git-token-file {tmp_path / 'github.token'}" in svc_text


def test_default_routing_custom_reviewer_pool_works_with_pool_and_router(
    tmp_path: Path,
) -> None:
    raw = _base_host(tmp_path)
    raw["delivery"] = {"reviewer_pool": "qa"}
    cfg = config.load(_write_yaml(tmp_path / "host.yml", raw))
    generated = delivery.default_routing_config(cfg)
    now = datetime(2026, 12, 24, 12, 0, tzinfo=UTC)
    facts = router.gather(_fake_paperclip("qa"), router.Place("co-1"), generated, now)
    assert len(facts.members["qa"]) == 1
    roster = pool.build(_fake_paperclip("qa"), "co-1", generated, "qa", now)
    assert roster.ranked == ("agent-1",)


def test_doctor_checks_default_routing_and_linger_states(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = config.load(_write_yaml(tmp_path / "host.yml", _base_host(tmp_path)))
    monkeypatch.setattr(shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(cli, "_http_health", lambda _url: (True, "HTTP 200"))
    monkeypatch.setattr(cli, "_tcp_open", lambda _host, _port: True)

    # Missing default routing file fails doctor before apply.
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *_args, **_kw: subprocess.CompletedProcess(
            args=[], returncode=0, stdout="Linger=no\n", stderr=""
        ),
    )
    results_no = {r.component: r for r in cli.run_doctor(cfg)}
    assert results_no["delivery"].ok is False
    assert "campo host apply" in results_no["delivery"].fix
    assert results_no["systemd"].ok is False
    assert "enable-linger" in results_no["systemd"].fix

    # After rendering, default routing check turns OK.
    render.render_all(cfg, systemd_dir=tmp_path / "units", repo_root=REPO_ROOT)
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *_args, **_kw: subprocess.CompletedProcess(
            args=[], returncode=0, stdout="Linger=yes\n", stderr=""
        ),
    )
    results_yes = {r.component: r for r in cli.run_doctor(cfg)}
    assert results_yes["delivery"].ok is True
    assert results_yes["systemd"].ok is True

    # Failing loginctl reports probe error distinctly.
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *_args, **_kw: subprocess.CompletedProcess(
            args=[], returncode=1, stdout="", stderr="bus unavailable"
        ),
    )
    results_err = {r.component: r for r in cli.run_doctor(cfg)}
    assert results_err["systemd"].ok is False
    assert "probe error" in results_err["systemd"].detail

    # Missing loginctl skips the systemd check cleanly.
    monkeypatch.setattr(
        shutil, "which", lambda name: None if name == "loginctl" else f"/usr/bin/{name}"
    )
    assert "systemd" not in {r.component for r in cli.run_doctor(cfg)}


def test_apply_live_prints_distinct_linger_and_probe_error_messages(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cfg = config.load(_write_yaml(tmp_path / "host.yml", _base_host(tmp_path)))
    rendered = render.render_all(
        cfg, systemd_dir=tmp_path / "units", repo_root=REPO_ROOT
    )
    monkeypatch.setattr(shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(subprocess, "run", lambda *_a, **_k: None)

    monkeypatch.setattr(cli, "_systemd_user_linger", lambda: (False, "Linger=no (u)"))
    cli._apply_live(cfg, rendered)  # pylint: disable=protected-access
    out_disabled = capsys.readouterr().out
    assert "enable-linger" in out_disabled

    monkeypatch.setattr(
        cli, "_systemd_user_linger", lambda: (False, "probe error: bus down")
    )
    cli._apply_live(cfg, rendered)  # pylint: disable=protected-access
    out_err = capsys.readouterr().out
    assert "could not check systemd user linger" in out_err
    assert "bus down" in out_err


def test_shared_account_survives_apply(tmp_path, monkeypatch):
    raw = _base_host(tmp_path)
    raw["delivery"] = {"enabled": True}
    for profile in raw["hermes"]["profiles"]:
        profile["model"]["quota_group"] = "shared"
    raw["routing"] = {
        "allowance": {
            "windows": {"short": {"length_minutes": 300, "max_age_minutes": 60}}
        }
    }
    host_path = _write_yaml(tmp_path / "host.yml", raw)
    cfg = config.load(host_path)
    staged = delivery.default_routing_path(cfg)
    allowances_path = staged.with_name(readings.FILE)
    allowances_path.parent.mkdir(parents=True, exist_ok=True)
    now = datetime.now(UTC)
    row = {
        "group": "shared",
        "window": "short",
        "remaining": 42.0,
        "resets_at": (now + timedelta(minutes=240)).isoformat(),
        "observed_at": (now - timedelta(minutes=5)).isoformat(),
        "source": "manual",
    }
    readings.update(
        allowances_path,
        ("shared", "short"),
        row,
        delivery.default_routing_config(cfg),
        now,
    )
    before = allowances_path.read_text(encoding="utf-8")

    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setattr(shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(subprocess, "run", lambda *_a, **_k: None)
    monkeypatch.setattr(cli, "_systemd_user_linger", lambda: (True, "Linger=yes"))
    monkeypatch.setattr(
        cli, "sync_host_paperclip_agents_if_configured", lambda _c: None
    )
    cli.main(["apply", str(host_path)])

    # `control_plane.routing.config` has no `load()`; reconcile.load_routing is
    # the real consumer of staged routing.json.
    loaded = reconcile.load_routing(str(staged))
    assert list(loaded["groups"].values()) == ["shared", "shared"]
    assert loaded["allowance"]["margin"] == 0.25
    assert loaded["allowance"]["windows"]["short"]["length_minutes"] == 300
    assert allowances_path.read_text(encoding="utf-8") == before
    parsed = readings.load(allowances_path, loaded, now)
    assert parsed[("shared", "short")]["remaining"] == 42.0
    facts = SimpleNamespace(
        members={"lead": [{"id": "a1", "metadata": {"campoIdentity": "lead"}}]},
        runs=[],
    )
    pref = allowance.read({"a1": "shared"}, staged, loaded, now, facts, "reviewer")
    assert pref.error == ""
    assert pref.paces["shared"].windows == frozenset({"short"})

    raw["routing"]["allowance"]["margin"] = 2
    with pytest.raises(ValueError, match="margin"):
        config.load(_write_yaml(tmp_path / "invalid.yml", raw))


def test_conflicting_quota_groups_and_custom_routing_rejected(tmp_path):
    raw = _base_host(tmp_path)
    raw["hermes"]["profiles"][0]["model"]["quota_group"] = "acct-a"
    raw["hermes"]["profiles"][1]["model"] = {
        "provider": "openai-codex",
        "name": "gpt-5.4",
        "quota_group": "acct-b",
    }
    with pytest.raises(ValueError, match="conflicting quota groups"):
        config.load(_write_yaml(tmp_path / "conflict.yml", raw))

    raw = _base_host(tmp_path)
    raw["delivery"] = {"routing_file": str(tmp_path / "custom-routing.json")}
    raw["routing"] = {
        "allowance": {
            "windows": {"short": {"length_minutes": 300, "max_age_minutes": 60}}
        }
    }
    with pytest.raises(ValueError, match="generated routing"):
        config.load(_write_yaml(tmp_path / "custom.yml", raw))
