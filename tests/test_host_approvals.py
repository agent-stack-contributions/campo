"""Tests for connected-host Hermes command approval settings."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml

from control_plane.host import approvals, cli, cli_output, config, hermes_units, render


def _write_yaml(path: Path, data: dict[str, Any]) -> Path:
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    return path


def _sample_host(tmp_path: Path, *, runtime: str = "container") -> dict[str, Any]:
    return {
        "name": "demo",
        "state_dir": str(tmp_path / "state"),
        "paperclip": {"port": 3100, "public_url": "http://127.0.0.1:3100"},
        "models": {"m": {"provider": "openai-codex", "name": "gpt-5.4"}},
        "default_model": "m",
        "hermes": {
            "runtime": runtime,
            "profiles": [
                {"id": "lead", "name": "Lead", "role": "lead", "port": 8642},
                {"id": "reviewer", "name": "Reviewer", "role": "review", "port": 8643},
            ],
        },
    }


def _rendered(tmp_path: Path, raw: dict[str, Any]) -> dict[str, Any]:
    cfg = config.load(_write_yaml(tmp_path / "host.yml", raw))
    return hermes_units.hermes_profile_config(
        cfg.hermes.profiles[0],
        profile_dir=cfg.state_dir / "hermes/lead",
        config=cfg,
    )


@pytest.mark.parametrize("mode", ["off", "smart", "manual"])
def test_approvals_inherit_and_override(tmp_path: Path, mode: str) -> None:
    raw = _sample_host(tmp_path)
    override = "smart" if mode == "manual" else "manual"
    raw["hermes"]["approvals"] = mode
    raw["hermes"]["profiles"][1]["approvals"] = override
    cfg = config.load(_write_yaml(tmp_path / "host.yml", raw))
    assert hermes_units.hermes_profile_config(
        cfg.hermes.profiles[0],
        profile_dir=cfg.state_dir / "hermes/lead",
        config=cfg,
    )["approvals"] == {"mode": mode}
    assert hermes_units.hermes_profile_config(
        cfg.hermes.profiles[1],
        profile_dir=cfg.state_dir / "hermes/reviewer",
        config=cfg,
    )["approvals"] == {"mode": override}
    render.render_all(cfg, systemd_dir=tmp_path / "systemd")
    lead_cfg = yaml.safe_load(
        (cfg.state_dir / "hermes/lead/config.yaml").read_text(encoding="utf-8")
    )
    reviewer_cfg = yaml.safe_load(
        (cfg.state_dir / "hermes/reviewer/config.yaml").read_text(encoding="utf-8")
    )
    assert lead_cfg["approvals"] == {"mode": mode}
    assert reviewer_cfg["approvals"] == {"mode": override}


@pytest.mark.parametrize("runtime", ["host", "container"])
def test_approvals_unquoted_off_default_and_warnings(
    tmp_path: Path, runtime: str, capsys: pytest.CaptureFixture[str]
) -> None:
    raw = _sample_host(tmp_path, runtime=runtime)
    assert "approvals" not in _rendered(tmp_path, raw)
    path = tmp_path / "host.yml"
    path.write_text(
        path.read_text(encoding="utf-8").replace(
            "id: lead", "id: lead\n    approvals: off"
        ),
        encoding="utf-8",
    )
    cfg = config.load(path)
    render.render_all(cfg, systemd_dir=tmp_path / "systemd")
    assert yaml.safe_load(
        (cfg.state_dir / "hermes/lead/config.yaml").read_text(encoding="utf-8")
    )["approvals"] == {"mode": "off"}
    assert "approvals" not in yaml.safe_load(
        (cfg.state_dir / "hermes/reviewer/config.yaml").read_text(encoding="utf-8")
    )
    plan = cli_output.plan_payload(cfg)
    assert [p["approvals"] for p in plan["hermes"]["profiles"]] == [
        "off",
        "Hermes default",
    ]
    assert bool(plan.get("warnings")) == (runtime == "host")
    lead, reviewer = approvals.approval_checks(cfg)
    assert lead.warning == (runtime == "host")
    assert lead.detail.startswith("off")
    assert not reviewer.warning
    assert reviewer.detail == "Hermes default"
    cli_output.print_plan(plan, as_json=False)
    out = capsys.readouterr().out
    assert "approvals=off" in out
    assert "approvals=Hermes default" in out
    doctor = cli.run_doctor(cfg)
    assert any(r.component == "hermes:lead" and r.check == "approvals" for r in doctor)


@pytest.mark.parametrize("invalid", [True, None, 0, "auto", {}, []])
def test_approvals_rejects_invalid_values(tmp_path: Path, invalid: object) -> None:
    raw = _sample_host(tmp_path)
    raw["hermes"]["profiles"][0]["approvals"] = invalid
    with pytest.raises(ValueError, match=r"hermes\.profiles\[0\]\.approvals"):
        _rendered(tmp_path, raw)
    raw["hermes"]["profiles"][0].pop("approvals")
    raw["hermes"]["approvals"] = invalid
    with pytest.raises(ValueError, match=r"hermes\.approvals"):
        _rendered(tmp_path, raw)
