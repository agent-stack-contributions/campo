"""Tests for staging catalog model entries into model-routes.json (CAM-175)."""

import json
from typing import Any
from unittest.mock import Mock

from control_plane.sandbox import (
    cli,
    hermes_dashboard,
    install,
    lifecycle,
    managed_models,
    models,
    settings,
    staff,
    staffing,
    team,
)

REVISION = "0" * 40


def catalog_plan(tmp_path):
    """A sandbox with a pooled alias and a plain catalog alias, both unassigned."""
    key = tmp_path / "codex.key"
    key.write_text("fixture-codex-key\n")
    key.chmod(0o600)
    conf = {
        "models": {
            "home": {"name": "local-model", "port": 11434},
            "codex-medium": {
                "name": "gpt-6.2-sol",
                "port": 4000,
                "api_key_file": "codex.key",
            },
            "ernie-direct": {"name": "ernie-4.5", "port": 11436},
        },
        "default_model": "home",
        "agent_models": {"lead": "home"},
        "routing": {"pools": {"engineering": {"models": ["codex-medium"]}}},
    }
    return models.model_plan(conf, tmp_path)


def test_every_catalog_alias_is_staged_as_a_route_of_its_own(tmp_path, monkeypatch):
    result = catalog_plan(tmp_path)
    assert result["catalog"] == {
        "codex-medium": {
            "name": "gpt-6.2-sol",
            "transport": "chat_completions",
            "port": 4000,
            "api_key_file": str(tmp_path / "codex.key"),
        },
        "ernie-direct": {
            "name": "ernie-4.5",
            "transport": "chat_completions",
            "port": 11436,
        },
        "home": {
            "name": "local-model",
            "transport": "chat_completions",
            "port": 11434,
        },
    }
    saved = {"revision": REVISION, **result}
    assert settings.applied(saved)["catalog"] == result["catalog"]
    probe = Mock()
    monkeypatch.setattr(lifecycle, "check_host_model", probe)
    keys = lifecycle.preflight_models(result)
    assert [call.args for call in probe.call_args_list] == [
        ("local-model", 11434, None),
        ("gpt-6.2-sol", 4000, "fixture-codex-key"),
        ("ernie-4.5", 11436, None),
    ]
    assert keys == {
        "default": None,
        "lead": None,
        "codex-medium": "fixture-codex-key",
        "ernie-direct": None,
        "home": None,
    }


def test_the_staged_catalog_reaches_the_guest_and_the_saved_routes(
    tmp_path, monkeypatch
):
    result = catalog_plan(tmp_path)
    lab = cli.Sandbox("limactl", tmp_path, "campo-test")
    sent: dict[str, Any] = {}
    monkeypatch.setattr(
        lab,
        "guest",
        lambda *args, capture=False, data=None: sent.update(json.loads(data)),
    )
    config = settings.applied({"revision": REVISION, **result})
    config["ports"] = {"paperclip": 3100}

    lab.manage(config, "model", model_keys={"codex-medium": "fixture-codex-key"})

    assert sent["catalog"] == {
        "codex-medium": {
            "name": "gpt-6.2-sol",
            "transport": "chat_completions",
            "port": 4000,
        },
        "ernie-direct": {
            "name": "ernie-4.5",
            "transport": "chat_completions",
            "port": 11436,
        },
        "home": {
            "name": "local-model",
            "transport": "chat_completions",
            "port": 11434,
        },
    }
    monkeypatch.setattr(install, "PRIVATE", tmp_path)
    install.save_model_routes(result["model"], sent)
    routes, keys = install.saved_model_routes()
    assert routes == {
        "default": sent["model"],
        **sent["catalog"],
        **sent["agent_models"],
    }
    assert keys == {"codex-medium": "fixture-codex-key"}


def test_a_removed_catalog_drops_its_staged_routes_from_the_record(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    lab = cli.Sandbox("unused-lima", tmp_path, "campo-test")
    old = {
        "revision": REVISION,
        "vm": settings.DEFAULT_VM,
        "model": {"name": "local-model", "port": 11434},
        "catalog": {
            "ernie-direct": {
                "name": "ernie-4.5",
                "transport": "chat_completions",
                "port": 11436,
            }
        },
    }
    lab.state.write_text(json.dumps(old))
    desired = {
        "revision": REVISION,
        "vm": settings.DEFAULT_VM,
        "model": settings.applied(old)["model"],
    }
    mode, target = lifecycle.operation(lab, desired)
    assert mode == "resume"
    assert "catalog" not in target


def test_add_settles_a_catalog_alias_the_policy_does_not_carry(tmp_path, monkeypatch):
    """`staff add --model <catalog-key>` settles an alias staged under `catalog`."""
    private = tmp_path
    directory = private / "team"
    directory.mkdir()
    (directory / team.POLICY).write_text(
        json.dumps({"companyId": "c", "projectId": "p"})
    )
    (directory / team.REGISTRY).write_text(
        json.dumps([{"port": 18642, "adminUrl": "http://127.0.0.1:18643"}])
    )
    plan = models.model_plan(
        {
            "models": {
                "home": {"name": "local-model", "port": 11434},
                "codex-medium": {"name": "gpt-6.2-sol", "port": 4000},
            },
            "default_model": "home",
        },
        private,
    )
    monkeypatch.setattr(install, "PRIVATE", private)
    install.save_model_routes(
        plan["model"],
        {
            "agent_models": {},
            "catalog": {
                alias: models.public(route) for alias, route in plan["catalog"].items()
            },
        },
    )
    agent_id = "11111111-1111-1111-1111-111111111111"
    profile = "paperclip-" + agent_id
    ready_row = {
        "id": agent_id,
        "name": "Reviewer",
        "lifecycleState": "ready",
        "adapterConfig": {
            "expectedProfile": profile,
            "apiBaseUrl": f"http://127.0.0.1:18642/p/{profile}",
        },
    }
    api = Mock()
    api.object.return_value = ready_row
    api.call.side_effect = lambda path, body=None, method=None: (
        []
        if path == "/api/companies/c/agents"
        or (path.endswith("/keys") and body is None)
        else {"id": "k1", "token": "tok"}
    )
    monkeypatch.setattr(team, "paperclip_owner", lambda directory, managed: api)
    monkeypatch.setattr(staffing, "hire", lambda *args, **kwargs: ready_row)
    pushed = Mock()
    monkeypatch.setattr(managed_models, "apply_peer", pushed)
    monkeypatch.setattr(hermes_dashboard, "put_soul", Mock())
    monkeypatch.setattr(hermes_dashboard, "put_env", Mock())

    result = staff.run(
        directory,
        {
            "action": "add",
            "identity": "reviewer",
            "name": "Reviewer",
            "role": "review",
            "model": "codex-medium",
        },
    )

    assert "model codex-medium" in result
    assert pushed.call_args.args[0] == directory
    assert pushed.call_args.args[2] == "codex-medium"


def test_settle_pushes_the_staged_route_for_a_pooled_alias(tmp_path, monkeypatch):
    """A pooled alias settles without hand-aligning the policy's own catalog."""
    agent_id = "11111111-2222-3333-4444-555555555555"
    profile = "paperclip-" + agent_id
    plan = models.model_plan(
        {
            "models": {
                "home": {"name": "local-model", "port": 11434},
                "codex-medium": {"name": "gpt-6.2-sol", "port": 4000},
            },
            "default_model": "home",
            "agent_models": {"lead": "home"},
            "routing": {"pools": {"engineering": {"models": ["codex-medium"]}}},
        },
        tmp_path,
    )
    directory = tmp_path / "team"
    directory.mkdir()
    (directory / team.POLICY).write_text(json.dumps({"companyId": "c"}))
    (directory / team.REGISTRY).write_text(
        json.dumps([{"port": 18642, "adminUrl": "http://127.0.0.1:18643"}])
    )
    monkeypatch.setattr(install, "PRIVATE", tmp_path)
    install.save_model_routes(
        plan["model"],
        {
            "agent_models": {
                role: models.public(route)
                for role, route in plan["agent_models"].items()
            },
            "catalog": {
                alias: models.public(route) for alias, route in plan["catalog"].items()
            },
        },
    )
    ready_row = {
        "id": agent_id,
        "name": "Ada",
        "status": "idle",
        "lifecycleState": "ready",
        "adapterConfig": {
            "managedProfile": True,
            "expectedProfile": profile,
            "apiBaseUrl": f"http://127.0.0.1:18642/p/{profile}",
        },
    }
    api = Mock()
    api.object.return_value = ready_row
    api.call.side_effect = lambda path, body=None, method=None: (
        [] if path.endswith("/keys") and body is None else {"id": "k1", "token": "tok"}
    )
    pushed = Mock()
    monkeypatch.setattr(managed_models, "apply_peer", pushed)
    monkeypatch.setattr(hermes_dashboard, "put_soul", Mock())
    monkeypatch.setattr(hermes_dashboard, "put_env", Mock())

    settled = staffing.settle(
        api,
        directory,
        {"id": agent_id},
        {"identity": "ada", "name": "Ada", "model": "codex-medium"},
    )

    assert settled["id"] == agent_id
    assert pushed.call_args.args[0] == directory
    assert pushed.call_args.args[2] == "codex-medium"
