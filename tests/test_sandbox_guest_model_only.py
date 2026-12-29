"""A model-only apply must still reconcile Paperclip campoModel changes."""

from typing import Any
from unittest.mock import Mock

import pytest

from control_plane.git_access import agent_access
from control_plane.sandbox import (
    approvals,
    compute,
    experiments,
    guest,
    install,
    lead_access,
    managed_models,
    services,
    settings,
    team,
    vault,
    worker_limits,
)


def _model_files(tmp_path, monkeypatch):
    monkeypatch.setattr(install, "PRIVATE", tmp_path / "private")
    monkeypatch.setattr(install, "STATE", tmp_path / "stack")
    private = install.PRIVATE
    private.mkdir(parents=True)
    model = {"name": "local", "port": 11434}
    variables = {
        "stack_components": {
            "hermes": {"approvals": approvals.DEFAULT, "roles": []},
            "forgejo": {"endpoint": "http://127.0.0.1:3300"},
        },
        "stack_sensitive": {"hermes": {}},
    }
    monkeypatch.setattr(guest, "inventory", lambda: variables)
    monkeypatch.setattr(compute, "stop_disabled", lambda *_a, **_k: None)
    monkeypatch.setattr(guest, "configure_packages", lambda _request: False)
    monkeypatch.setattr(worker_limits, "reconcile", lambda *_a, **_k: False)
    monkeypatch.setattr(compute, "reconcile", lambda *_a, **_k: None)
    monkeypatch.setattr(experiments, "apply_and_provision", lambda *_a, **_k: False)
    settings.atomic_json(private / "verified-model.json", model)
    monkeypatch.setattr(install, "saved_model_routes", lambda: ({"default": model}, {}))
    monkeypatch.setattr(install, "read_model_key", lambda: None)
    verified = Mock()
    monkeypatch.setattr(guest, "verify", verified)
    return model, verified


def _unchanged_model_only(tmp_path, monkeypatch, *, with_policy):
    model, verified = _model_files(tmp_path, monkeypatch)
    private = install.PRIVATE
    configure_models = Mock()
    monkeypatch.setattr(guest, "configure_models", configure_models)
    reconcile = Mock()
    monkeypatch.setattr(managed_models, "reconcile", reconcile)
    api = Mock()
    monkeypatch.setattr(team, "paperclip_owner", lambda *_a: api)
    if with_policy:
        directory = private / "team"
        directory.mkdir()
        settings.atomic_json(directory / team.POLICY, {"companyId": "c"})
    return model, reconcile, configure_models, verified


def test_model_only_early_return_still_reconciles_managed_models(tmp_path, monkeypatch):
    # Every local model file matches the request, so only a Paperclip
    # metadata.campoModel change could need work. The early return must
    # still reconcile instead of only verifying.
    model, reconcile, configure_models, verified = _unchanged_model_only(
        tmp_path, monkeypatch, with_policy=True
    )

    guest.model_only({"model": model})

    verified.assert_called_once()
    configure_models.assert_not_called()
    assert reconcile.call_count == 1
    args, kwargs = reconcile.call_args
    assert args[0] == install.PRIVATE / "team"
    assert args[1] == {"companyId": "c"}
    assert kwargs == {"default_changed": False, "require_idle_when_needed": True}


def test_model_only_early_return_without_team_policy_does_not_reconcile(
    tmp_path, monkeypatch
):
    model, reconcile, configure_models, _verified = _unchanged_model_only(
        tmp_path, monkeypatch, with_policy=False
    )

    guest.model_only({"model": model})

    configure_models.assert_not_called()
    reconcile.assert_not_called()


def test_model_only_early_return_applies_changed_campo_model(tmp_path, monkeypatch):
    """End to end: only the Paperclip campoModel changes, the profile follows."""
    from tests import dashboard_fixture as dashboard
    from tests.test_sandbox_staffing import managed, team_directory

    private = tmp_path / "private"
    private.mkdir()
    monkeypatch.setattr(install, "PRIVATE", private)
    monkeypatch.setattr(install, "STATE", tmp_path / "stack")
    routes = {
        "default": {"name": "local", "port": 11434},
        "review": {"name": "review-model", "port": 4000},
        "other": {"name": "other-model", "port": 4001},
    }
    directory = team_directory(private, routes, {}, {})
    (directory / team.POLICY).write_text('{"companyId": "c"}')
    agent = managed("agent-id", "Ada", metadata={"campoModel": "review"})
    api = Mock()
    api.call.side_effect = lambda path, *_a, **_k: (
        [] if path.endswith("/live-runs") else [agent]
    )
    monkeypatch.setattr(team, "paperclip_owner", lambda *_a: api)
    docker = dashboard.install(monkeypatch, managed_models)

    model = routes["default"]
    variables = {
        "stack_components": {
            "hermes": {"approvals": approvals.DEFAULT, "roles": []},
            "forgejo": {},
        },
        "stack_sensitive": {"hermes": {}},
    }
    monkeypatch.setattr(guest, "inventory", lambda: variables)
    monkeypatch.setattr(compute, "stop_disabled", lambda *_a, **_k: None)
    monkeypatch.setattr(guest, "configure_packages", lambda _request: False)
    monkeypatch.setattr(worker_limits, "reconcile", lambda *_a, **_k: False)
    monkeypatch.setattr(compute, "reconcile", lambda *_a, **_k: None)
    monkeypatch.setattr(experiments, "apply_and_provision", lambda *_a, **_k: False)
    settings.atomic_json(private / "verified-model.json", model)
    monkeypatch.setattr(install, "saved_model_routes", lambda: ({"default": model}, {}))
    monkeypatch.setattr(install, "read_model_key", lambda: None)
    monkeypatch.setattr(guest, "verify", lambda *_a, **_k: None)
    monkeypatch.setattr(guest, "configure_models", Mock(side_effect=AssertionError))

    guest.model_only({"model": model})
    assert dashboard.writes(docker)[-1]["config"]["model"]["default"] == "review-model"

    docker.reset_mock()
    agent["metadata"] = {"campoModel": "other"}
    guest.model_only({"model": model})
    assert dashboard.writes(docker)[-1]["config"]["model"]["default"] == "other-model"


def _live_run_model_only(tmp_path, monkeypatch):
    """Early-return model_only with the real require_idle and a live-runs feed."""
    from tests import dashboard_fixture as dashboard
    from tests.test_sandbox_staffing import managed, team_directory

    private = tmp_path / "private"
    private.mkdir()
    monkeypatch.setattr(install, "PRIVATE", private)
    monkeypatch.setattr(install, "STATE", tmp_path / "stack")
    routes = {
        "default": {"name": "local", "port": 11434},
        "review": {"name": "review-model", "port": 4000},
        "other": {"name": "other-model", "port": 4001},
    }
    directory = team_directory(private, routes, {}, {})
    (directory / team.POLICY).write_text('{"companyId": "c"}')
    agent = managed("agent-id", "Ada", metadata={"campoModel": "review"})
    live_runs: list[dict[str, Any]] = []
    api = Mock()
    api.call.side_effect = lambda path, *_a, **_k: (
        live_runs if path.endswith("/live-runs") else [agent]
    )
    monkeypatch.setattr(team, "paperclip_owner", lambda *_a: api)
    docker = dashboard.install(monkeypatch, managed_models)

    model = routes["default"]
    variables = {
        "stack_components": {
            "hermes": {"approvals": approvals.DEFAULT, "roles": []},
            "forgejo": {},
        },
        "stack_sensitive": {"hermes": {}},
    }
    monkeypatch.setattr(guest, "inventory", lambda: variables)
    monkeypatch.setattr(compute, "stop_disabled", lambda *_a, **_k: None)
    monkeypatch.setattr(guest, "configure_packages", lambda _request: False)
    monkeypatch.setattr(worker_limits, "reconcile", lambda *_a, **_k: False)
    monkeypatch.setattr(compute, "reconcile", lambda *_a, **_k: None)
    monkeypatch.setattr(experiments, "apply_and_provision", lambda *_a, **_k: False)
    settings.atomic_json(private / "verified-model.json", model)
    monkeypatch.setattr(install, "saved_model_routes", lambda: ({"default": model}, {}))
    monkeypatch.setattr(install, "read_model_key", lambda: None)
    verified = Mock()
    monkeypatch.setattr(guest, "verify", verified)
    monkeypatch.setattr(guest, "configure_models", Mock(side_effect=AssertionError))
    return model, agent, live_runs, docker, verified


def test_model_only_unchanged_routes_succeed_during_live_run(tmp_path, monkeypatch):
    # Real require_idle, one live run, but every route digest already matches
    # managed-models.json: the apply is a no-op and must not be refused.
    from tests import dashboard_fixture as dashboard

    model, _agent, live_runs, docker, verified = _live_run_model_only(
        tmp_path, monkeypatch
    )
    guest.model_only({"model": model})  # populate managed-models.json
    assert dashboard.writes(docker)[-1]["config"]["model"]["default"] == "review-model"

    docker.reset_mock()
    live_runs.append({"id": "run-1"})
    guest.model_only({"model": model})

    assert verified.call_count == 2
    assert dashboard.writes(docker) == []


def test_model_only_changed_campo_model_refused_during_live_run(tmp_path, monkeypatch):
    # Real require_idle, one live run, and a campoModel change: the guard
    # runs before the first profile change, so nothing is written.
    from tests import dashboard_fixture as dashboard

    model, agent, live_runs, docker, verified = _live_run_model_only(
        tmp_path, monkeypatch
    )
    guest.model_only({"model": model})  # populate managed-models.json with review
    assert dashboard.writes(docker)[-1]["config"]["model"]["default"] == "review-model"

    docker.reset_mock()
    agent["metadata"] = {"campoModel": "other"}
    live_runs.append({"id": "run-1"})
    with pytest.raises(RuntimeError, match="Wait for active Paperclip runs"):
        guest.model_only({"model": model})

    assert verified.call_count == 1
    assert dashboard.writes(docker) == []


@pytest.mark.parametrize("mode", ["unchanged", "changed", "vault_only"])
@pytest.mark.parametrize(
    "recovers", [True, False], ids=["reset_then_healthy", "never_healthy"]
)
def test_apply_waits_for_paperclip(tmp_path, monkeypatch, mode, recovers):
    model, verified = _model_files(tmp_path, monkeypatch)
    directory = install.PRIVATE / "team"
    directory.mkdir()
    settings.atomic_json(
        directory / team.POLICY,
        {
            "paperclipApiUrl": "http://127.0.0.1:8000",
            "companyId": "c",
            "projectId": "p",
        },
    )
    (install.PRIVATE / "paperclip-password").write_text("fixture")
    monkeypatch.setattr(install, "play", Mock())
    monkeypatch.setattr(install, "save_inventory", Mock())
    monkeypatch.setattr(managed_models, "reconcile", Mock())
    apply = guest.model_only
    replies: list[Any] = []
    if mode == "changed":
        model = {**model, "name": "new"}
        monkeypatch.setattr(guest, "change_team_model", Mock(return_value=True))
        monkeypatch.setattr(guest, "apply_model", Mock())
        monkeypatch.setattr(guest, "apply_slot_settings", Mock())
        monkeypatch.setattr(install, "rewrite_firewall", Mock())
        monkeypatch.setattr(approvals, "apply_team", Mock())
        replies = [[]]  # live runs
    elif mode == "vault_only":
        apply = guest.vault_only
        replies = _vault_enrollment(directory, monkeypatch)

    clock = Mock()
    clock.monotonic.side_effect = lambda: clock.sleep.call_count * 2
    monkeypatch.setattr(services, "time", clock)
    health = "/api/health"
    ok = {"status": "ok"}
    api = Mock(
        side_effect=[ConnectionResetError(), {"status": "starting"}, ok, {}, *replies]
    )
    monkeypatch.setattr(services.Api, "call", api)
    if not recovers:
        api.side_effect = ConnectionResetError
        with pytest.raises(
            RuntimeError, match="Timed out waiting for Paperclip health"
        ):
            apply({"model": model})
        assert [c.args for c in api.call_args_list] == [(health,)] * (180 // 2)
        verified.assert_not_called()
        api.reset_mock()
        api.side_effect = [ok, {}, *replies]

    apply({"model": model})
    verified.assert_called_once()
    paths = [c.args[0] for c in api.call_args_list]
    expected = [health] * (3 if recovers else 1) + ["/api/auth/sign-in/email"]
    if mode == "vault_only":
        expected += [
            "/api/agents/me",
            "/api/agents/lead",
            "/api/projects/p",
            health,
            "/api/auth/sign-in/email",
        ]
    elif mode == "changed":
        expected.append("/api/companies/c/live-runs")
    assert paths == expected


def _vault_enrollment(directory, monkeypatch):
    monkeypatch.setattr(vault, "set_requested_inventory", Mock())
    monkeypatch.setattr(vault, "update_workers", Mock())
    monkeypatch.setattr(guest, "apply_slot_settings", Mock())
    settings.atomic_json(directory / "forgejo-agent-access.json", {})
    monkeypatch.setattr(team, "admitted_repository", Mock(return_value="demo"))
    access = Mock()
    access.read_secret.return_value = b"fixture"
    access.uuid.side_effect = str
    access.Enrollment.approved.return_value.repository = f"{team.ORGANIZATION}/demo"
    monkeypatch.setattr(agent_access, "reconcile", Mock(return_value=access))
    monkeypatch.setattr(lead_access, "container", Mock())
    monkeypatch.setattr(lead_access, "docker", Mock())
    return [
        {"id": "lead"},
        {
            "id": "lead",
            "companyId": "c",
            "adapterType": "hermes_gateway",
            "adapterConfig": {"apiBaseUrl": "https://campo-hermes:8443"},
            "lifecycleState": "ready",
        },
        {"leadAgentId": "lead"},
        {"status": "ok"},
        {},  # subsequent model_only
    ]
