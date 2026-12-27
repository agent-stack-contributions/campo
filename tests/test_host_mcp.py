"""Tests for optional per-profile `mcp_servers` on connected host deployments."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
import yaml

from control_plane.host import config, render

REPO_ROOT = Path(__file__).resolve().parents[1]


def _write_yaml(path: Path, data: dict[str, Any]) -> Path:
    path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    return path


def _sample_host(tmp_path: Path) -> dict[str, Any]:
    return {
        "name": "dev-vm",
        "state_dir": str(tmp_path / "state"),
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
                },
            ],
        },
    }


def test_host_profile_mcp_servers_render_and_preserve_on_reapply(
    tmp_path: Path,
) -> None:
    raw = _sample_host(tmp_path)
    raw["hermes"]["profiles"][0]["mcp_servers"] = {
        "priors": {
            "url": "https://mypriors.com/mcp",
            "tools": {
                "include": ["rank_models", "pareto_frontier"],
                "resources": False,
                "prompts": False,
            },
        },
        "local-helper": {"url": "http://127.0.0.1:8080/mcp"},
    }
    cfg = config.load(_write_yaml(tmp_path / "mcp.yml", raw))
    render.render_all(cfg, systemd_dir=tmp_path / "systemd", repo_root=REPO_ROOT)

    lead_cfg_path = cfg.state_dir / "hermes" / "lead" / "config.yaml"
    lead_cfg = yaml.safe_load(lead_cfg_path.read_text(encoding="utf-8"))
    expected = {
        "priors": {
            "url": "https://mypriors.com/mcp",
            "tools": {
                "include": ["rank_models", "pareto_frontier"],
                "resources": False,
                "prompts": False,
            },
        },
        "local-helper": {"url": "http://127.0.0.1:8080/mcp"},
    }
    assert lead_cfg["mcp_servers"] == expected

    # Re-apply preserves mcp_servers and leaves profiles without mcp_servers clean.
    render.render_all(cfg, systemd_dir=tmp_path / "systemd", repo_root=REPO_ROOT)
    assert (
        yaml.safe_load(lead_cfg_path.read_text(encoding="utf-8"))["mcp_servers"]
        == expected
    )
    reviewer_cfg = yaml.safe_load(
        (cfg.state_dir / "hermes" / "reviewer" / "config.yaml").read_text(
            encoding="utf-8"
        )
    )
    assert "mcp_servers" not in reviewer_cfg


@pytest.mark.parametrize(
    ("bad_mcp", "match"),
    [
        ({"bad": {"url": "http://example.com/mcp"}}, "https://"),
        ({"bad": {"url": "https://u:p@mypriors.com/mcp"}}, "credentials"),
        ({"bad": {"url": "https://mypriors.com/mcp", "extra": 1}}, "unknown keys"),
        (
            {"bad": {"url": "https://mypriors.com/mcp", "tools": {"include": []}}},
            "non-empty list",
        ),
        (
            {
                "bad": {
                    "url": "https://mypriors.com/mcp",
                    "tools": {"include": ["a"], "exclude": ["b"]},
                }
            },
            "both include and exclude",
        ),
        (
            {
                "bad": {
                    "url": "https://mypriors.com/mcp",
                    "tools": {"resources": "no"},
                }
            },
            "must be a boolean",
        ),
    ],
)
def test_host_profile_mcp_servers_reject_invalid_entries(
    tmp_path: Path, bad_mcp: Any, match: str
) -> None:
    raw = _sample_host(tmp_path)
    raw["hermes"]["profiles"][0]["mcp_servers"] = bad_mcp
    with pytest.raises(ValueError, match=match):
        config.load(_write_yaml(tmp_path / "bad-mcp.yml", raw))


def test_container_runtime_allows_internal_service_mcp_with_env_headers(
    tmp_path: Path,
) -> None:
    raw = _sample_host(tmp_path)
    raw["hermes"]["runtime"] = "container"
    raw["hermes"]["profiles"][0]["mcp_servers"] = {
        "gdrive": {
            "url": "http://gdrive-mcp:8055/mcp",
            "headers": {"Authorization": "Bearer ${GDRIVE_MCP_TOKEN}"},
            "tools": {
                "include": ["drive_list_drives", "drive_search", "drive_read_file"],
                "resources": False,
                "prompts": False,
            },
        }
    }
    cfg = config.load(_write_yaml(tmp_path / "container-mcp.yml", raw))
    render.render_all(cfg, systemd_dir=tmp_path / "systemd", repo_root=REPO_ROOT)

    lead_cfg = yaml.safe_load(
        (cfg.state_dir / "hermes" / "lead" / "config.yaml").read_text(encoding="utf-8")
    )
    assert lead_cfg["mcp_servers"]["gdrive"] == {
        "url": "http://gdrive-mcp:8055/mcp",
        "headers": {"Authorization": "Bearer ${GDRIVE_MCP_TOKEN}"},
        "tools": {
            "include": ["drive_list_drives", "drive_search", "drive_read_file"],
            "resources": False,
            "prompts": False,
        },
    }


@pytest.mark.parametrize(
    ("runtime", "bad_mcp", "match"),
    [
        (
            "host",
            {"gdrive": {"url": "http://gdrive-mcp:8055/mcp"}},
            "loopback host",
        ),
        (
            "container",
            {"remote": {"url": "http://example.com/mcp"}},
            "single-label internal service name",
        ),
        (
            "container",
            {
                "gdrive": {
                    "url": "http://gdrive-mcp:8055/mcp",
                    "headers": {"Authorization": "Bearer raw-literal-secret"},
                }
            },
            r"\$\{ENV_VAR\}",
        ),
        (
            "container",
            {
                "gdrive": {
                    "url": "http://gdrive-mcp:8055/mcp",
                    "headers": {"X-API-Key": "raw-literal-key"},
                }
            },
            r"\$\{ENV_VAR\}",
        ),
        (
            "container",
            {"numeric": {"url": "http://134744072:8055/mcp"}},
            "single-label internal service name",
        ),
        (
            "container",
            {"hex": {"url": "http://0xa9fea9fe:8055/mcp"}},
            "single-label internal service name",
        ),
        (
            "container",
            {"octal": {"url": "http://017700000001:8055/mcp"}},
            "single-label internal service name",
        ),
        (
            "container",
            {"trailing": {"url": "http://gdrive-mcp-:8055/mcp"}},
            "single-label internal service name",
        ),
        (
            "container",
            {"gdrive": {"url": "http://gdrive-mcp:8055/mcp", "headers": {}}},
            "non-empty mapping",
        ),
        (
            "container",
            {
                "gdrive": {
                    "url": "http://gdrive-mcp:8055/mcp",
                    "headers": {"Bad Header": "ok"},
                }
            },
            "valid HTTP header name",
        ),
        (
            "container",
            {
                "gdrive": {
                    "url": "http://gdrive-mcp:8055/mcp",
                    "headers": {"Bad\x07Name": "ok"},
                }
            },
            "valid HTTP header name",
        ),
        (
            "container",
            {
                "gdrive": {
                    "url": "http://gdrive-mcp:8055/mcp",
                    "headers": {"X-Trace": "ok\x07value"},
                }
            },
            "control characters",
        ),
        (
            "container",
            {
                "gdrive": {
                    "url": "http://gdrive-mcp:8055/mcp",
                    "headers": {"X-Trace": "ok\x7fvalue"},
                }
            },
            "control characters",
        ),
        (
            "container",
            {
                "gdrive": {
                    "url": "http://gdrive-mcp:8055/mcp",
                    "headers": {"X-Trace": "one", "x-trace": "two"},
                }
            },
            "duplicate header name",
        ),
        (
            "container",
            {
                "gdrive": {
                    "url": "http://gdrive-mcp:8055/mcp",
                    "headers": {"X-Trace": "one", " X-Trace ": "two"},
                }
            },
            "duplicate header name",
        ),
    ],
)
def test_internal_mcp_and_header_validation_fail_closed(
    tmp_path: Path, runtime: str, bad_mcp: Any, match: str
) -> None:
    raw = _sample_host(tmp_path)
    raw["hermes"]["runtime"] = runtime
    raw["hermes"]["profiles"][0]["mcp_servers"] = bad_mcp
    with pytest.raises(ValueError, match=match):
        config.load(_write_yaml(tmp_path / "bad-internal-mcp.yml", raw))
