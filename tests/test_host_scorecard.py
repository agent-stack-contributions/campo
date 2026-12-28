"""Tests for connected-host automated quality/cost scorecard timer and HTML view."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

from control_plane.advisory import collect
from control_plane.host import cli, config, render, scorecard, scorecard_html

REPO_ROOT = Path(__file__).resolve().parents[1]


def _write_yaml(path: Path, data: dict[str, Any]) -> Path:
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    return path


def _host_with_scorecard(tmp_path: Path) -> dict[str, Any]:
    token_file = tmp_path / "github.token"
    token_file.write_text("ghp_fixture\n", encoding="utf-8")
    token_file.chmod(0o600)
    return {
        "name": "team-vm",
        "state_dir": str(tmp_path / "state"),
        "paperclip": {
            "port": 3100,
            "public_url": "https://paperclip.example.com",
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
                }
            ],
        },
        "zulip": {
            "enabled": True,
            "url": "https://chat.example.com",
        },
        "git_provider": {
            "kind": "github",
            "repository": "acme/service",
            "token_file": str(token_file),
        },
    }


def test_scorecard_auto_enables_and_respects_opt_out(tmp_path: Path) -> None:
    cfg = config.load(
        _write_yaml(tmp_path / "host.yml", _host_with_scorecard(tmp_path))
    )
    assert cfg.scorecard.enabled is True
    assert cfg.scorecard.company_id == "co-1"
    assert cfg.scorecard.interval_minutes == 15

    opt_out = _host_with_scorecard(tmp_path)
    opt_out["scorecard"] = {"enabled": False}
    cfg_off = config.load(_write_yaml(tmp_path / "off.yml", opt_out))
    assert cfg_off.scorecard.enabled is False

    bad = _host_with_scorecard(tmp_path)
    bad["scorecard"] = {"interval_minutes": 1}
    with pytest.raises(ValueError, match="interval_minutes"):
        config.load(_write_yaml(tmp_path / "bad.yml", bad))


def test_render_writes_scorecard_timer_and_web_assets(tmp_path: Path) -> None:
    cfg = config.load(
        _write_yaml(tmp_path / "host.yml", _host_with_scorecard(tmp_path))
    )
    unit_dir = tmp_path / "units"
    rendered = render.render_all(cfg, systemd_dir=unit_dir, repo_root=REPO_ROOT)

    assert rendered["scorecard_units"] == [
        "campo-scorecard-team-vm.service",
        "campo-scorecard-team-vm.timer",
    ]
    web_dir = Path(rendered["web_dir"])
    assert (web_dir / "index.html").is_file()
    assert (web_dir / "scorecard.html").is_file()
    assert (web_dir / "scorecard.json").is_file()
    assert (web_dir / "scorecard.txt").is_file()

    landing = (web_dir / "index.html").read_text(encoding="utf-8")
    assert "https://paperclip.example.com" in landing
    assert "https://chat.example.com" in landing
    assert 'href="scorecard/"' in landing
    assert 'href="scorecard.json"' in landing

    nested = (web_dir / "scorecard/index.html").read_text(encoding="utf-8")
    assert 'href="../index.html"' in nested
    assert 'href="../scorecard.json"' in nested
    html_page = (web_dir / "scorecard.html").read_text(encoding="utf-8")
    assert 'href="index.html"' in html_page
    assert 'href="scorecard.json"' in html_page

    svc = (unit_dir / "campo-scorecard-team-vm.service").read_text(encoding="utf-8")
    assert "control_plane.host.scorecard" in svc
    assert f"--snapshot-dir {cfg.state_dir}" in svc
    assert "--company-id co-1" in svc
    assert f"--git-token-file {tmp_path / 'github.token'}" in svc
    assert "EnvironmentFile=-" not in svc

    tmr = (unit_dir / "campo-scorecard-team-vm.timer").read_text(encoding="utf-8")
    assert "OnUnitActiveSec=15min" in tmr
    assert "Unit=campo-scorecard-team-vm.service" in tmr


def test_render_scorecard_html_escapes_untrusted_text(tmp_path: Path) -> None:
    data: dict[str, Any] = {
        "schema": "campo-scorecard/1",
        "as_of": "2026-12-24T12:00:00+00:00",
        "by_identity": [
            {
                "name": "<script>alert(1)</script>",
                "delivered": 2,
                "accepted": 1,
                "wilson_95": [0.1, 0.9],
                "review_rounds": {"tasks_measured": 2, "mean": 1.5, "median": 1.5},
                "runs_total": 3,
                "failure_or_timeout_rate": 0.0,
                "tokens": None,
                "marginal_cost_usd": "1.25",
                "cost_per_accepted_usd": "1.25",
            }
        ],
        "by_model": [],
    }
    scorecard.write_scorecard_outputs(
        tmp_path,
        data,
        host_name="team-<vm>",
        paperclip_url="javascript:alert(1)",
    )
    html_text = (tmp_path / "scorecard.html").read_text(encoding="utf-8")
    assert "<script>" not in html_text
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html_text
    assert "team-&lt;vm&gt;" in html_text
    assert "javascript:" not in html_text
    assert json.loads((tmp_path / "scorecard.json").read_text(encoding="utf-8")) == data


def test_apply_live_and_doctor_include_scorecard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = config.load(
        _write_yaml(tmp_path / "host.yml", _host_with_scorecard(tmp_path))
    )
    rendered = render.render_all(
        cfg, systemd_dir=tmp_path / "units", repo_root=REPO_ROOT
    )
    calls: list[list[str]] = []

    def fake_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, stdout="Linger=yes\n", stderr="")

    monkeypatch.setattr(shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(subprocess, "run", fake_run)
    cli._apply_live(cfg, rendered)  # pylint: disable=protected-access
    assert [
        "/usr/bin/systemctl",
        "--user",
        "enable",
        "--now",
        "campo-scorecard-team-vm.timer",
    ] in calls

    monkeypatch.setattr(cli, "_http_health", lambda _url: (True, "HTTP 200"))
    monkeypatch.setattr(cli, "_tcp_open", lambda _host, _port: True)
    results = {r.component: r for r in cli.run_doctor(cfg)}
    assert results["scorecard"].ok is True


@pytest.mark.parametrize("publish", [True, False])
def test_scorecard_main_runs_collect_with_temp_bundles_and_publishes_all_outputs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, publish: bool
) -> None:
    out_dir = tmp_path / "web"
    token_file = tmp_path / "github.token"
    token_file.write_text("ghp_fixture\n", encoding="utf-8")
    token_file.chmod(0o600)
    seen_cmd: list[str] = []

    def fake_run(cmd: list[str], check: bool = False) -> None:
        assert check is True
        seen_cmd.extend(cmd)
        out_idx = cmd.index("--out") + 1
        snap_idx = cmd.index("--publish-scores") + 1
        bundles_file = Path(cmd[out_idx])
        assert out_dir not in bundles_file.parents
        bundles_file.write_text(
            json.dumps(
                [
                    {
                        "issue": {"identifier": "ACME-1", "status": "done"},
                        "agents": {"a1": {"campoIdentity": "miriam"}},
                        "runs": [
                            {
                                "agentId": "a1",
                                "billingMode": "api",
                                "costUsd": "0.123456789012345678901234567890",
                                "usageJson": {"model": "gpt-5.4"},
                            }
                        ],
                    }
                ]
            ),
            encoding="utf-8",
        )
        if not publish:
            return
        (Path(cmd[snap_idx]) / "score-snapshot.json").write_text(
            '{"schema": "campo-scores/1"}\n', encoding="utf-8"
        )

    monkeypatch.setattr(subprocess, "run", fake_run)
    scorecard.main(
        [
            "--paperclip-url",
            "http://127.0.0.1:3100",
            "--company-id",
            "co-1",
            "--git-provider",
            "github",
            "--git-url",
            "https://api.github.com",
            "--repository",
            "acme/service",
            "--output-dir",
            str(out_dir),
            "--host-name",
            "team-vm",
            "--public-paperclip-url",
            "https://paperclip.example.com",
            "--git-token-file",
            str(token_file),
        ]
    )
    assert "control_plane.advisory.collect" in seen_cmd
    assert "--company-id" in seen_cmd
    assert "--git-token-file" in seen_cmd
    assert not (out_dir / "bundles.json").exists()
    assert (out_dir.parent / "score-snapshot.json").is_file() is publish
    assert (out_dir / "scorecard/index.html").is_file()
    assert (out_dir / "scorecard.txt").is_file()
    assert (out_dir / "scorecard.html").is_file()
    parsed = json.loads((out_dir / "scorecard.json").read_text(encoding="utf-8"))
    assert parsed["by_identity"][0]["marginal_cost_usd"] == (
        "0.123456789012345678901234567890"
    )


def test_scorecard_env_file_inheritance_unit_line_and_doctor(tmp_path: Path) -> None:
    delivery_env = tmp_path / "delivery.env"
    delivery_env.write_text("PAPERCLIP_API_KEY=pk\n", encoding="utf-8")
    delivery_env.chmod(0o600)
    custom_env = tmp_path / "scorecard.env"

    inherited = _host_with_scorecard(tmp_path)
    inherited["delivery"] = {"env_file": str(delivery_env)}
    cfg_inh = config.load(_write_yaml(tmp_path / "inh.yml", inherited))
    assert cfg_inh.scorecard.env_file == delivery_env.resolve()

    unit_dir = tmp_path / "units-inh"
    render.render_all(cfg_inh, systemd_dir=unit_dir, repo_root=REPO_ROOT)
    svc_inh = (unit_dir / "campo-scorecard-team-vm.service").read_text(encoding="utf-8")
    assert f"EnvironmentFile={delivery_env.resolve()}\n" in svc_inh
    assert "EnvironmentFile=-" not in svc_inh

    checks_ok = {c.detail: c for c in scorecard.doctor_scorecard(cfg_inh)}
    assert any(c.check.startswith("env file") and c.ok for c in checks_ok.values())
    assert any(c.detail == "present" for c in checks_ok.values())

    explicit = _host_with_scorecard(tmp_path)
    explicit["delivery"] = {"env_file": str(delivery_env)}
    explicit["scorecard"] = {"env_file": str(custom_env)}
    cfg_exp = config.load(_write_yaml(tmp_path / "exp.yml", explicit))
    assert cfg_exp.scorecard.env_file == custom_env.resolve()

    unit_dir_exp = tmp_path / "units-exp"
    render.render_all(cfg_exp, systemd_dir=unit_dir_exp, repo_root=REPO_ROOT)
    svc_exp = (unit_dir_exp / "campo-scorecard-team-vm.service").read_text(
        encoding="utf-8"
    )
    assert f"EnvironmentFile={custom_env.resolve()}\n" in svc_exp
    assert "EnvironmentFile=-" not in svc_exp

    checks_missing = scorecard.doctor_scorecard(cfg_exp)
    env_check = next(c for c in checks_missing if c.check.startswith("env file"))
    assert env_check.ok is False
    assert "missing" in env_check.detail


def test_refresh_scorecard_args_accepted_by_advisory_collect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out_dir = tmp_path / "web"
    token_file = tmp_path / "github.token"
    token_file.write_text("ghp_fixture\n", encoding="utf-8")
    token_file.chmod(0o600)
    monkeypatch.setenv("PAPERCLIP_API_KEY", "pc_test_key")

    agent_id = "00000000-0000-4000-8000-000000000001"
    login = "pc-" + agent_id.replace("-", "")
    fake_readers = collect.Readers(
        list_issues=lambda page, _limit: (
            [
                {
                    "id": "issue-1",
                    "identifier": "ACME-1",
                    "title": "Demo task",
                    "status": "done",
                    "startedAt": "2026-12-20T10:00:00Z",
                    "completedAt": "2026-12-20T12:00:00Z",
                }
            ]
            if page == 1
            else []
        ),
        list_agents=lambda page, _limit: (
            [
                {
                    "id": agent_id,
                    "metadata": {
                        "campoIdentity": "miriam",
                        "campoRole": "engineer",
                        "campoModel": "gpt-5.4",
                    },
                }
            ]
            if page == 1
            else []
        ),
        list_runs=lambda page, _limit: (
            [
                {
                    "id": "run-1",
                    "agentId": agent_id,
                    "issueId": "issue-1",
                    "status": "succeeded",
                    "createdAt": "2026-12-20T11:00:00Z",
                    "costUsd": "0.25",
                    "billingMode": "api",
                    "usageJson": {"model": "gpt-5.4"},
                }
            ]
            if page == 1
            else []
        ),
        list_comments=lambda _issue_id, page, _limit: (
            [{"body": "Shipped as PR #7.", "created_at": "2026-12-20T11:30:00Z"}]
            if page == 1
            else []
        ),
        get_pull=lambda _number: {
            "number": 7,
            "user": {"login": login},
            "created_at": "2026-12-20T10:30:00Z",
            "merged": True,
            "merged_at": "2026-12-20T12:00:00Z",
            "closed_at": None,
            "state": "closed",
            "head": {"sha": "headsha"},
            "base": {"sha": "basesha"},
            "labels": [],
        },
        list_reviews=lambda _number, page, _limit: [],
        get_status=lambda _sha: {
            "statuses": [
                {
                    "context": "campo/check",
                    "status": "success",
                    "created_at": "2026-12-20T11:45:00Z",
                }
            ]
        },
    )
    monkeypatch.setattr(collect, "live_readers", lambda _settings: fake_readers)

    def run_in_process(cmd: list[str], check: bool = False) -> None:
        assert check is True
        assert cmd[:3] == [sys.executable, "-m", "control_plane.advisory.collect"]
        collect.main(cmd[3:])

    monkeypatch.setattr(subprocess, "run", run_in_process)
    scorecard.main(
        [
            "--paperclip-url",
            "http://127.0.0.1:3100",
            "--company-id",
            "co-1",
            "--git-provider",
            "github",
            "--git-url",
            "https://api.github.com",
            "--repository",
            "acme/service",
            "--output-dir",
            str(out_dir),
            "--host-name",
            "team-vm",
            "--public-paperclip-url",
            "https://paperclip.example.com",
            "--git-token-file",
            str(token_file),
        ]
    )
    snap = json.loads(
        (out_dir.parent / "score-snapshot.json").read_text(encoding="utf-8")
    )
    assert isinstance(snap, dict)
    card = json.loads((out_dir / "scorecard.json").read_text(encoding="utf-8"))
    assert any(r["name"] == "miriam" for r in card["by_identity"])
    assert any(r["name"] == "gpt-5.4" for r in card["by_model"])
    assert "miriam" in (out_dir / "scorecard.html").read_text(encoding="utf-8")
    assert "miriam" in (out_dir / "scorecard.txt").read_text(encoding="utf-8")

    assert (out_dir.parent / "score-snapshot.json").stat().st_mode & 0o777 == 0o600
    assert "miriam" in (out_dir / "scorecard/index.html").read_text(encoding="utf-8")
    for path in out_dir.rglob("*"):
        if path.is_file():
            text = path.read_text(encoding="utf-8")
            for private in (
                "Demo task",
                "pc_test_key",
                "ghp_fixture",
                "ACME-1",
                agent_id,
            ):
                assert private not in text
            assert not path.name.startswith("score-snapshot")


def test_scorecard_omits_links_with_credentials() -> None:
    page = scorecard_html.render_scorecard_html(
        {},
        host_name="vm",
        paperclip_url="https://user:fixture@example.com",
        zulip_url="https://chat.example.com/?token=fixture",
    )
    assert "fixture" not in page


def test_upgrade_adds_directory_index_without_resetting_results(tmp_path: Path) -> None:
    cfg = config.load(
        _write_yaml(tmp_path / "host.yml", _host_with_scorecard(tmp_path))
    )
    web = scorecard.write_initial_web_assets(cfg)
    (web / "scorecard/index.html").unlink()
    legacy = [
        web / name
        for name in (
            "score-snapshot.json",
            "score-snapshot.lock",
            "score-snapshot.json.tmp-123",
        )
    ]
    for path in legacy:
        path.write_text("private", encoding="utf-8")
    saved = json.dumps(
        {"as_of": "2026-12-20T12:00:00Z", "by_identity": [], "by_model": []}
    )
    (web / "scorecard.json").write_text(saved, encoding="utf-8")
    scorecard.write_initial_web_assets(cfg)
    assert not any(path.exists() for path in legacy)
    assert (web / "scorecard.json").read_text(encoding="utf-8") == saved
    assert "2026-12-20T12:00:00Z" in (web / "scorecard/index.html").read_text(
        encoding="utf-8"
    )


def test_scorecard_main_honors_explicit_snapshot_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out_dir = tmp_path / "web"
    snap_dir = tmp_path / "private-snapshots"
    snap_dir.mkdir()

    def fake_collect(
        cmd: list[str], **_kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        Path(cmd[cmd.index("--out") + 1]).write_text("[]", encoding="utf-8")
        (
            Path(cmd[cmd.index("--publish-scores") + 1]) / "score-snapshot.json"
        ).write_text('{"ok": true}', encoding="utf-8")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(subprocess, "run", fake_collect)
    scorecard.main(
        [
            "--paperclip-url",
            "http://127.0.0.1:3100",
            "--company-id",
            "c1",
            "--git-provider",
            "forgejo",
            "--git-url",
            "http://127.0.0.1:3000",
            "--repository",
            "org/repo",
            "--output-dir",
            str(out_dir),
            "--snapshot-dir",
            str(snap_dir),
            "--host-name",
            "vm",
        ]
    )
    assert (snap_dir / "score-snapshot.json").read_text("utf-8") == '{"ok": true}'
    assert (snap_dir / "score-snapshot.json").stat().st_mode & 0o777 == 0o600
    assert not (out_dir / "score-snapshot.json").exists()
    assert not (out_dir.parent / "score-snapshot.json").exists()


@pytest.mark.parametrize("relative", ["", "nested"])
def test_scorecard_main_rejects_snapshot_dir_inside_output_dir(
    tmp_path: Path, relative: str
) -> None:
    out_dir = tmp_path / "web"
    snap_dir = out_dir / relative if relative else out_dir
    with pytest.raises(ValueError, match="outside the scorecard web directory"):
        scorecard.main(
            [
                "--paperclip-url",
                "http://127.0.0.1:3100",
                "--company-id",
                "c1",
                "--git-provider",
                "forgejo",
                "--git-url",
                "http://127.0.0.1:3000",
                "--repository",
                "org/repo",
                "--output-dir",
                str(out_dir),
                "--snapshot-dir",
                str(snap_dir),
                "--host-name",
                "vm",
            ]
        )
