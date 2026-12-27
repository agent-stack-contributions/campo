"""Tests for container-mode dynamic hiring slots, HAProxy Host rewrite, and policy."""

from __future__ import annotations

import json
import shutil
import stat
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

from control_plane.host import cli, config, hiring, internal_tls, render

REPO_ROOT = Path(__file__).resolve().parents[1]


def _write_yaml(path: Path, data: dict[str, Any]) -> Path:
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    return path


def _container_host(
    tmp_path: Path, *, hiring_cfg: dict[str, Any] | None = None
) -> dict[str, Any]:
    raw: dict[str, Any] = {
        "name": "cloud-vm",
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
    }
    raw["hiring"] = {"enabled": True, **(hiring_cfg or {})}
    return raw


@pytest.mark.parametrize("hiring_cfg", [None, {}, {"slots": 2}])
def test_container_host_leaves_hiring_off_unless_enabled(
    tmp_path: Path, hiring_cfg: dict[str, Any] | None
) -> None:
    raw = _container_host(tmp_path)
    del raw["hiring"]
    if hiring_cfg is not None:
        raw["hiring"] = hiring_cfg
    cfg = config.load(_write_yaml(tmp_path / "host.yml", raw))
    assert cfg.hiring.enabled is False

    rendered = render.render_all(cfg, repo_root=REPO_ROOT)
    assert rendered["hire_compose"] is None
    assert rendered["hire_policy"] is None
    paperclip = Path(rendered["paperclip_compose"]).read_text(encoding="utf-8")
    assert "PAPERCLIP_HERMES_PROFILE_POLICY_FILE" not in paperclip


def test_enabled_hiring_has_two_slots_and_checks_collisions(tmp_path: Path) -> None:
    cfg = config.load(_write_yaml(tmp_path / "host.yml", _container_host(tmp_path)))
    assert cfg.hiring.enabled is True
    assert cfg.hiring.slots == 2

    off = config.load(
        _write_yaml(
            tmp_path / "off.yml",
            _container_host(tmp_path, hiring_cfg={"enabled": False}),
        )
    )
    assert off.hiring.enabled is False

    collide = _container_host(tmp_path, hiring_cfg={"base_gateway_port": 8642})
    with pytest.raises(ValueError, match="collide"):
        config.load(_write_yaml(tmp_path / "collide.yml", collide))

    host_mode = _container_host(tmp_path, hiring_cfg={"enabled": True})
    host_mode["hermes"]["runtime"] = "host"
    with pytest.raises(ValueError, match="runtime: 'container'"):
        config.load(_write_yaml(tmp_path / "host-mode.yml", host_mode))

    no_tls_explicit = _container_host(tmp_path, hiring_cfg={"enabled": True})
    no_tls_explicit["hermes"]["internal_tls"] = False
    with pytest.raises(ValueError, match=r"hermes\.internal_tls: true"):
        config.load(_write_yaml(tmp_path / "no-tls-on.yml", no_tls_explicit))


def test_render_wires_slots_haproxy_host_rewrite_tls_and_least_privilege(
    tmp_path: Path,
) -> None:
    model_env = tmp_path / "model.env"
    model_env.write_text("CLAUDE_CODE_OAUTH_TOKEN=tok\n", encoding="utf-8")
    model_env.chmod(0o600)
    raw = _container_host(tmp_path, hiring_cfg={"model_env_file": str(model_env)})
    cfg = config.load(_write_yaml(tmp_path / "host.yml", raw))
    rendered = render.render_all(cfg, repo_root=REPO_ROOT)

    hire_compose = yaml.safe_load(
        Path(rendered["hire_compose"]).read_text(encoding="utf-8")
    )
    slot1 = hire_compose["services"]["hire-slot-1"]
    assert slot1["environment"]["HERMES_UID"] == "1011"
    assert "PAPERCLIP_API_KEY" not in slot1["environment"]
    assert "GITHUB_TOKEN" not in slot1["environment"]
    assert "github.token" not in str(slot1)
    assert slot1["volumes"][0]["volume"]["subpath"] == "active"

    routes_cfg = (hiring.hire_dir(cfg.state_dir) / "hire-slot-1-routes.cfg").read_text(
        encoding="utf-8"
    )
    assert "http-request set-header Host 127.0.0.1:9119" in routes_cfg
    assert "timeout client 300s" in routes_cfg
    assert "timeout server 300s" in routes_cfg

    store1 = hire_compose["services"]["hire-slot-1-store"]
    assert "install -m 0400 -o 1011 -g 1011" in store1["entrypoint"][2]
    assert (
        "/run/secrets/host-admin.token /var/lib/hermes-slot/admin.token"
        in (store1["entrypoint"][2])
    )
    dash1 = hire_compose["services"]["hire-slot-1-dashboard"]
    assert dash1["depends_on"] == {
        "hire-slot-1-store": {"condition": "service_completed_successfully"}
    }
    assert dash1["environment"]["HERMES_DASHBOARD_SESSION_TOKEN"] == (
        "file:/var/lib/hermes-slot/admin.token"  # noqa: S105 -- file path pointer
    )
    assert all("host-admin.token" not in str(v) for v in dash1["volumes"])
    assert all("admin.token:ro" not in str(v) for v in dash1["volumes"])

    shared_routes = (
        REPO_ROOT / "components/agent-runtime/hermes/hire/routes.cfg"
    ).read_text(encoding="utf-8")
    assert "http-request set-header Host 127.0.0.1:9119" in shared_routes

    tok1 = hiring.hire_dir(cfg.state_dir) / "hire-slot-1-admin.token"
    assert stat.S_IMODE(tok1.stat().st_mode) == 0o600

    policy = json.loads(Path(rendered["hire_policy"]).read_text(encoding="utf-8"))
    assert policy["allowReportingLineHires"] is True
    assert policy["gatewayHost"] == "https://hermes-tls-proxy"
    assert len(policy["slots"]) == 2
    assert policy["slots"][0]["adminUrl"] == "https://hermes-tls-proxy:9150"
    assert policy["slots"][1]["adminUrl"] == "https://hermes-tls-proxy:9151"

    pc_compose = yaml.safe_load(
        Path(rendered["paperclip_compose"]).read_text(encoding="utf-8")
    )
    assert (
        pc_compose["services"]["server"]["environment"][
            "PAPERCLIP_HERMES_PROFILE_POLICY_FILE"
        ]
        == hiring.POLICY_MOUNT_PATH
    )

    nginx_conf = (
        internal_tls.internal_tls_dir(cfg.state_dir) / "nginx.conf"
    ).read_text(encoding="utf-8")
    assert "set $upstream http://hire-slot-1:8650;" in nginx_conf
    assert "set $upstream http://hire-slot-1:9150;" in nginx_conf
    assert "set $upstream http://hire-slot-2:9151;" in nginx_conf
    assert "hire-slot-1-routes" not in nginx_conf


def test_doctor_and_apply_include_hiring_slots(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    model_env = tmp_path / "model.env"
    model_env.write_text("CLAUDE_CODE_OAUTH_TOKEN=tok\n", encoding="utf-8")
    model_env.chmod(0o600)
    raw = _container_host(tmp_path, hiring_cfg={"model_env_file": str(model_env)})
    cfg = config.load(_write_yaml(tmp_path / "host.yml", raw))
    rendered = render.render_all(cfg, repo_root=REPO_ROOT)

    monkeypatch.setattr(shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(cli, "_http_health", lambda _url: (True, "HTTP 200"))
    monkeypatch.setattr(cli, "_tcp_open", lambda _host, _port: True)
    results = {r.component: r for r in cli.run_doctor(cfg)}
    assert results["hiring:policy"].ok is True
    assert results["hiring:slot-1"].ok is True
    assert results["hiring:slot-2"].ok is True
    assert results["hiring:model_env"].ok is True

    calls: list[list[str]] = []

    def fake_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, stdout="Linger=yes\n", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    cli._apply_live(cfg, rendered)  # pylint: disable=protected-access
    assert [
        "/usr/bin/docker",
        "compose",
        "-f",
        rendered["hire_compose"],
        "up",
        "-d",
        "--wait",
    ] in calls


def test_routes_config_digest_label_changes_with_ports(tmp_path: Path) -> None:
    cfg1 = config.load(_write_yaml(tmp_path / "p1.yml", _container_host(tmp_path)))
    r1 = render.render_all(cfg1, repo_root=REPO_ROOT)
    c1 = yaml.safe_load(Path(r1["hire_compose"]).read_text(encoding="utf-8"))
    d1 = c1["services"]["hire-slot-1-routes"]["labels"][
        hiring.HIRE_ROUTES_CONFIG_DIGEST_LABEL
    ]
    assert len(d1) == 64

    cfg2 = config.load(
        _write_yaml(
            tmp_path / "p2.yml",
            _container_host(
                tmp_path,
                hiring_cfg={"base_gateway_port": 8750, "base_dashboard_port": 9250},
            ),
        )
    )
    r2 = render.render_all(cfg2, repo_root=REPO_ROOT)
    c2 = yaml.safe_load(Path(r2["hire_compose"]).read_text(encoding="utf-8"))
    d2 = c2["services"]["hire-slot-1-routes"]["labels"][
        hiring.HIRE_ROUTES_CONFIG_DIGEST_LABEL
    ]
    assert d2 != d1


@pytest.mark.parametrize(
    ("field", "port"),
    [
        ("base_dashboard_port", 9118),
        ("base_dashboard_port", 9119),
        ("base_gateway_port", 18641),
        ("base_gateway_port", 18642),
    ],
)
def test_hiring_rejects_internal_loopback_port_collision(
    tmp_path: Path, field: str, port: int
) -> None:
    path = _write_yaml(
        tmp_path / f"{field}-{port}.yml",
        _container_host(tmp_path, hiring_cfg={"slots": 2, field: port}),
    )
    with pytest.raises(ValueError, match="collide"):
        config.load(path)
