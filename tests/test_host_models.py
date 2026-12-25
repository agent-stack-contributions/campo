"""Tests for host YAML models catalog, default_model, and starter config rendering."""

from pathlib import Path

import pytest
import yaml

from control_plane.host import cli, config, render
from tests.test_host_deployment import _sample_host_dict, _write_yaml

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_host_config_supports_models_catalog_default_and_canonical_slugs(
    tmp_path: Path,
) -> None:
    raw = _sample_host_dict(tmp_path)
    raw["models"] = {
        "codex": {
            "provider": "openai-codex",
            "name": "gpt-5.4",
            "reasoning_effort": "high",
        },
        "opus": {"provider": "claude-subscription", "name": "claude-opus-4-6"},
    }
    raw["default_model"] = "codex"
    del raw["hermes"]["profiles"][0]["model"]
    raw["hermes"]["profiles"][1]["model"] = "opus"
    raw["hermes"]["profiles"].append(
        {
            "id": "analyst",
            "name": "Analyst",
            "role": "analyst",
            "port": 8644,
            "model": {"provider": "custom", "name": "local-ernie"},
        }
    )

    loaded = config.load(_write_yaml(tmp_path / "catalog.yml", raw))
    assert set(loaded.models) == {"codex", "opus"}
    assert loaded.default_model == "codex"
    assert loaded.hermes.profiles[0].model_key == "codex"
    assert loaded.hermes.profiles[0].model.name == "gpt-5.4"
    assert loaded.hermes.profiles[1].model_key == "opus"
    assert loaded.hermes.profiles[1].model.provider == "claude-subscription"
    assert loaded.hermes.profiles[2].model_key is None
    assert loaded.hermes.profiles[2].model.name == "local-ernie"

    payload = cli._plan_payload(loaded)  # pylint: disable=protected-access
    assert payload["default_model"] == "codex"
    assert payload["models"] == {
        "codex": "openai-codex/gpt-5.4",
        "opus": "claude-subscription/claude-opus-4-6",
    }
    assert payload["hermes"]["profiles"][0]["model_key"] == "codex"
    assert "model_key" not in payload["hermes"]["profiles"][2]

    for bad_mutator, match in (
        (lambda d: d.update(name="dev_vm"), "name must match"),
        (
            lambda d: d.update(default_model="missing"),
            "default_model must name a key in models",
        ),
        (
            lambda d: d["hermes"]["profiles"][1].update(model="missing"),
            "must name a key in models: missing",
        ),
        (
            lambda d: (d.pop("default_model"), d["hermes"]["profiles"][0].pop("model")),
            "required unless default_model is set",
        ),
        (
            lambda d: d.update(models={}),
            "models must be a non-empty mapping",
        ),
    ):
        broken = _sample_host_dict(tmp_path)
        broken["models"] = {"codex": {"provider": "openai-codex", "name": "gpt-5.4"}}
        broken["default_model"] = "codex"
        bad_mutator(broken)
        with pytest.raises(ValueError, match=match):
            config.load(_write_yaml(tmp_path / "invalid.yml", broken))


def test_host_example_connected_vm_loads_and_renders(tmp_path: Path) -> None:
    loaded = config.load(REPO_ROOT / "examples" / "host" / "connected-vm.yml")
    assert loaded.default_model == "claude-lead"
    assert [p.model_key for p in loaded.hermes.profiles] == [
        "claude-lead",
        "claude-architect",
        "codex-reviewer",
    ]
    overridden = config.HostConfig(
        name=loaded.name,
        state_dir=tmp_path / "rendered",
        paperclip=loaded.paperclip,
        hermes=loaded.hermes,
        models=loaded.models,
        default_model=loaded.default_model,
        zulip=loaded.zulip,
        git_provider=loaded.git_provider,
        delivery=loaded.delivery,
    )
    rendered = render.render_all(
        overridden, systemd_dir=tmp_path / "systemd", repo_root=REPO_ROOT
    )
    assert Path(rendered["paperclip_compose"]).is_file()
    assert len(rendered["systemd_units"]) == 3
    assert (overridden.state_dir / "hermes" / "lead" / "config.yaml").is_file()
    assert (overridden.state_dir / "hermes" / "architect" / "config.yaml").is_file()
    assert (overridden.state_dir / "hermes" / "reviewer" / "config.yaml").is_file()
    # Verify rendered Hermes config contains the expected provider and model.
    lead_cfg = yaml.safe_load(
        (overridden.state_dir / "hermes" / "lead" / "config.yaml").read_text(
            encoding="utf-8"
        )
    )
    assert lead_cfg["model"]["provider"] == "claude-subscription"
    assert lead_cfg["model"]["default"] == "your-lead-model"
    assert lead_cfg["model"]["reasoning_effort"] == "medium"
    arch_cfg = yaml.safe_load(
        (overridden.state_dir / "hermes" / "architect" / "config.yaml").read_text(
            encoding="utf-8"
        )
    )
    assert arch_cfg["model"]["default"] == "your-architect-model"
    assert arch_cfg["model"]["reasoning_effort"] == "high"
    rev_cfg = yaml.safe_load(
        (overridden.state_dir / "hermes" / "reviewer" / "config.yaml").read_text(
            encoding="utf-8"
        )
    )
    assert rev_cfg["model"]["provider"] == "openai-codex"
    assert rev_cfg["model"]["default"] == "your-reviewing-model"
    assert rev_cfg["model"]["reasoning_effort"] == "medium"
