"""Verify `sandbox review` and `settings.export` round-trip through `settings.load`."""

from pathlib import Path
from typing import Any

from control_plane.sandbox import lifecycle, models, settings
from tests.test_sandbox_lifecycle import NEW, OLD, lab  # noqa: F401 -- pytest fixture

REVISION = OLD
LEAD = "99999999-8888-4777-8666-555555555555"


def test_export_round_trips_models_routing_and_delivery(tmp_path: Path) -> None:
    token = tmp_path / "forgejo-read.token"
    token.write_text("read-only\n", encoding="utf-8")
    source_path = tmp_path / "sandbox.yml"
    source_path.write_text(
        f"revision: {REVISION}\n"
        "models:\n"
        "  local: {name: qwen-coder, port: 18818}\n"
        "  reviewer: {name: claude-sonnet-4-6, port: 18819, transport: responses}\n"
        "default_model: local\n"
        "agent_models:\n"
        "  lead: local\n"
        "  qa: reviewer\n"
        "organization:\n"
        "  lead_instructions: Coordinate small PRs.\n"
        "  peers:\n"
        "    - id: build\n"
        "      name: Builder\n"
        "      role: qa\n"
        "      can_hire: false\n"
        "      instructions: Review pull requests.\n"
        "routing:\n"
        "  enabled: true\n"
        "  allowance:\n"
        "    windows:\n"
        "      short: {length_minutes: 300, max_age_minutes: 60}\n"
        "    margin: 0.4\n"
        "  pools:\n"
        "    qa:\n"
        "      models: [reviewer]\n"
        "delivery:\n"
        "  reviewer_pool: qa\n"
        f"  lead: {LEAD}\n"
        "  sla_hours: 12\n"
        f"  token_file: {token}\n",
        encoding="utf-8",
    )
    loaded = settings.load(source_path, default_revision=lambda: REVISION)
    state: dict[str, Any] = {
        "revision": REVISION,
        "vm": settings.DEFAULT_VM,
        "model": loaded["model"],
        "catalog": loaded["catalog"],
        "agent_models": loaded["agent_models"],
        "organization": loaded["organization"],
        "routing": loaded["routing"],
        "delivery": loaded["delivery"],
    }

    exported = settings.export(state)
    assert "model" not in exported
    assert "catalog" not in exported
    assert set(exported["models"]) == {"local", "reviewer"}
    assert exported["default_model"] == "local"
    assert exported["agent_models"] == {"lead": "local", "qa": "reviewer"}

    reloaded_path = tmp_path / "exported.yaml"
    reloaded_path.write_text(settings.document(exported), encoding="utf-8")
    reloaded = settings.load(reloaded_path, default_revision=lambda: REVISION)
    assert reloaded == loaded


def test_review_export_and_apply_round_trip_for_model_sandboxes(
    lab: Any,  # noqa: F811 -- pytest fixture from test_sandbox_lifecycle
    tmp_path: Path,
    capsys: Any,
    monkeypatch: Any,
) -> None:
    monkeypatch.setattr(lifecycle, "check_host_model", lambda *_args: None)
    # Catalog-based state round-trip via `lifecycle.review` -> `lifecycle.apply`.
    source = tmp_path / "source.yml"
    source.write_text(
        f"revision: {OLD}\n"
        "models:\n"
        "  local: {name: qwen-coder, port: 18818}\n"
        "default_model: local\n",
        encoding="utf-8",
    )
    desired = settings.load(source, default_revision=lambda: OLD)
    saved_state = {
        "revision": OLD,
        "vm": desired["vm"],
        "model": desired["model"],
        "catalog": desired["catalog"],
        "agent_models": desired["agent_models"],
        "ports": {"paperclip": 3100},
        "instance_id": "keep-catalog",
    }
    settings.atomic_json(lab.state, saved_state)
    lifecycle.review(lab, None)
    exported_text = capsys.readouterr().out
    exported_path = tmp_path / "exported-catalog.yaml"
    exported_path.write_text(exported_text, encoding="utf-8")
    assert '"models"' in exported_text
    assert '"default_model"' in exported_text
    reloaded = settings.load(exported_path, default_revision=lambda: NEW)
    assert reloaded["model"] == desired["model"]
    assert reloaded["catalog"] == desired["catalog"]

    lifecycle.apply(lab, exported_path)
    assert lab.read()["instance_id"] == "keep-catalog"
    assert not lab.pending.exists()
    capsys.readouterr()

    # Pre-catalog single-model state record also exports as `models` + `default_model`.
    legacy_model = {
        "name": "legacy-local",
        "port": 18820,
        "transport": "chat_completions",
    }
    legacy_state = {
        "revision": OLD,
        "ports": {"paperclip": 3100},
        "instance_id": "keep-legacy-model",
        "model": legacy_model,
    }
    settings.atomic_json(lab.state, legacy_state)
    lifecycle.review(lab, None)
    legacy_exported_path = tmp_path / "exported-legacy.yaml"
    legacy_exported_path.write_text(capsys.readouterr().out, encoding="utf-8")
    legacy_reloaded = settings.load(legacy_exported_path, default_revision=lambda: NEW)
    assert legacy_reloaded["model"] == legacy_model
    lifecycle.apply(lab, legacy_exported_path)
    assert lab.read()["instance_id"] == "keep-legacy-model"


def test_export_round_trips_fallback_models_and_synthesizes_missing_target(
    tmp_path: Path,
) -> None:
    key = tmp_path / "backup.key"
    key.write_text("backup-secret\n", encoding="utf-8")
    claude_key = tmp_path / "claude.token"
    claude_key.write_text("oauth-token\n", encoding="utf-8")

    # Local primary + keyed fallback, plus Claude subscription primary -> Haiku fallback.
    local_conf = {
        "revision": REVISION,
        "models": {
            "primary": {"name": "local-qwen", "port": 18818, "fallback": "backup"},
            "backup": {
                "name": "gpt-backup",
                "endpoint": "https://10.0.0.5:4000/v1",
                "transport": "responses",
                "api_key_file": str(key),
            },
        },
        "default_model": "primary",
    }
    path_local = tmp_path / "local-fb.yml"
    path_local.write_text(settings.document(local_conf), encoding="utf-8")
    loaded_local = settings.load(path_local, default_revision=lambda: REVISION)
    exported_local = settings.export({"revision": REVISION, **loaded_local})
    path_local_out = tmp_path / "local-fb-out.yml"
    path_local_out.write_text(settings.document(exported_local), encoding="utf-8")
    assert (
        settings.load(path_local_out, default_revision=lambda: REVISION) == loaded_local
    )

    # Simulate state with Claude fallback whose target alias was pruned from `catalog`.
    claude_plan = models.model_plan(
        {
            "models": {
                "sonnet": {
                    "name": "claude-sonnet-4-6",
                    "port": 3128,
                    "transport": models.CLAUDE,
                    "api_key_file": str(claude_key),
                    "fallback": "haiku",
                },
                "haiku": {
                    "name": "claude-haiku-4-5",
                    "port": 3128,
                    "transport": models.CLAUDE,
                    "api_key_file": str(claude_key),
                },
            },
            "default_model": "sonnet",
        },
        tmp_path,
    )
    pruned_state = {
        "revision": REVISION,
        "model": claude_plan["model"],
        "catalog": {"sonnet": claude_plan["catalog"]["sonnet"]},
    }
    exported_claude = settings.export(pruned_state)
    assert exported_claude["models"]["sonnet"]["fallback"] == "sonnet-fallback"
    path_claude_out = tmp_path / "claude-fb-out.yml"
    path_claude_out.write_text(settings.document(exported_claude), encoding="utf-8")
    reloaded_claude = settings.load(path_claude_out, default_revision=lambda: REVISION)
    assert reloaded_claude["model"] == claude_plan["model"]
