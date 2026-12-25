"""Keep Paperclip's explicit model binding when applying sandbox settings."""

import json
from typing import Any
from unittest.mock import Mock

import pytest

from control_plane.sandbox import (
    install,
    lifecycle,
    managed_models,
    staff,
    staffing,
    team,
)
from tests import dashboard_fixture as dashboard
from tests.test_sandbox_staffing import managed, team_directory


@pytest.mark.parametrize("default_changed", [False, True])
def test_pooled_hire_keeps_its_paperclip_model_on_apply(
    tmp_path, monkeypatch, default_changed
):
    routes = {
        "default": {"name": "local", "port": 11434},
        "pool-model": {"name": "pooled-model", "port": 4000},
    }
    directory = team_directory(tmp_path, routes, {}, {})
    (directory / team.POLICY).write_text('{"companyId": "c"}')
    agents: list[dict[str, Any]] = []
    api = Mock()

    def paperclip(path, body=None):
        if path.endswith("/agents"):
            return agents
        if path.endswith("/agent-hires"):
            agent = managed("new-id", body["name"], metadata=body["metadata"])
            agents.append(agent)
            return {"agent": agent}
        return [] if body is None else {"token": "test-paperclip-token"}

    api.call.side_effect = paperclip
    api.object.side_effect = lambda _: agents[0]
    docker = dashboard.install(monkeypatch, managed_models)
    staff.hiring(
        api,
        directory,
        "c",
        {
            "identity": "pooled",
            "name": "Pooled",
            "role": "engineering",
            "model": "pool-model",
        },
    )
    assert staffing.model_of(agents[0]) == "pool-model"
    marker = directory / "managed-models.json"
    original = json.loads(marker.read_text())
    assert original["new-id"]
    assert dashboard.writes(docker)[-1]["config"]["model"]["default"] == "pooled-model"

    routes["default"]["name"] = "new-default"
    (tmp_path / "model-routes.json").write_text(json.dumps(routes))
    docker.reset_mock()
    managed_models.reconcile(
        directory, {"companyId": "c"}, api, default_changed=default_changed
    )
    docker.assert_not_called()
    assert json.loads(marker.read_text()) == original

    # An older apply recorded the wrong route; the first corrected apply repairs it.
    managed_models.apply_agent(
        directory, agents[0], routes["default"], None, assigned=False
    )
    docker.reset_mock()
    managed_models.reconcile(
        directory, {"companyId": "c"}, api, default_changed=default_changed
    )
    assert dashboard.writes(docker)[-1]["config"]["model"]["default"] == "pooled-model"
    assert json.loads(marker.read_text()) == original


def test_explicit_campo_model_wins_over_seeded_routes_and_must_exist(
    tmp_path, monkeypatch
):
    routes = {
        route: {"name": route, "port": 11434}
        for route in ("default", "docs", "writers", "chosen")
    }
    directory = team_directory(
        tmp_path, routes, {"docs": "docs-id"}, {"docs": "writers"}
    )
    api = Mock()
    api.call.return_value = [
        managed(
            "docs-id",
            "Docs",
            metadata={
                "campoIdentity": "docs",
                "campoRole": "writers",
                "campoModel": "chosen",
            },
        )
    ]
    apply = Mock()
    monkeypatch.setattr(managed_models, "apply_agent", apply)
    managed_models.reconcile(directory, {"companyId": "c"}, api, default_changed=True)
    apply.assert_called_once_with(
        directory,
        api.call.return_value[0],
        routes["chosen"],
        "chosen-key",
        assigned=True,
    )
    del routes["chosen"]
    (tmp_path / "model-routes.json").write_text(json.dumps(routes))
    apply.reset_mock()
    with pytest.raises(
        RuntimeError,
        match=r"Docs.*campoModel.*chosen.*not in the sandbox model catalog",
    ):
        managed_models.reconcile(
            directory, {"companyId": "c"}, api, default_changed=True
        )
    apply.assert_not_called()


def test_catalog_and_seeded_assignment_with_same_name_use_separate_routes(
    tmp_path, monkeypatch
):
    default, seeded, pooled = (
        {"name": name, "port": port}
        for name, port in [("local", 11434), ("seeded", 11435), ("pooled", 11436)]
    )
    directory = team_directory(
        tmp_path, {}, {"review": "seed-id"}, {"review": "reviewers"}
    )
    config = {
        "model": default,
        "agent_models": {"review": seeded},
        "catalog": {"review": pooled},
    }
    monkeypatch.setattr(install, "PRIVATE", tmp_path)
    monkeypatch.setattr(lifecycle, "check_route_model", Mock())
    monkeypatch.setattr(lifecycle, "endpoint_key", lambda route: route["name"] + "-key")
    keys = lifecycle.preflight_models(config)
    install.save_model_routes(default, config | {"model_keys": keys})
    apply = Mock()
    monkeypatch.setattr(managed_models, "apply_agent", apply)
    explicit = managed("new-id", "Pooled", metadata={"campoModel": "review"})
    inherited = managed(
        "seed-id",
        "Seeded",
        metadata={"campoIdentity": "review", "campoRole": "reviewers"},
    )
    api = Mock()
    api.call.return_value = [explicit, inherited]
    managed_models.apply_peer(directory, explicit, "review", catalog=True)
    managed_models.reconcile(directory, {"companyId": "c"}, api, default_changed=False)
    assert [call.args[2:4] for call in apply.call_args_list] == [
        (pooled, "pooled-key"),
        (pooled, "pooled-key"),
        (seeded, "seeded-key"),
    ]

    install.save_model_routes(default, {"agent_models": {"review": seeded}})
    with pytest.raises(
        RuntimeError, match=r"Pooled.*campoModel.*not in the sandbox model catalog"
    ):
        managed_models.reconcile(
            directory, {"companyId": "c"}, api, default_changed=False
        )

    # A catalog alias alone is not an assignment for the identically named seed.
    install.save_model_routes(default, {"catalog": {"review": pooled}})
    api.call.return_value = [inherited]
    apply.reset_mock()
    managed_models.reconcile(directory, {"companyId": "c"}, api, default_changed=True)
    apply.assert_called_once_with(directory, inherited, default, None, assigned=False)


def test_reconcile_skips_paused_managed_profile_until_resumed(tmp_path, monkeypatch):
    """Paused identities keep upgrades unblocked and reconcile once resumed."""
    routes = {
        "default": {"name": "local", "port": 11434},
        "review": {"name": "review-model", "port": 4000},
    }
    directory = team_directory(tmp_path, routes, {}, {})
    (directory / team.POLICY).write_text('{"companyId": "c"}')
    paused = managed(
        "paused-id",
        "David Lindner",
        metadata={"campoModel": "review", "campoRole": "reviewers"},
    )
    paused["lifecycleState"] = "paused"
    paused["status"] = "paused"
    api = Mock()
    api.call.return_value = [paused]
    docker = dashboard.install(monkeypatch, managed_models)

    managed_models.reconcile(directory, {"companyId": "c"}, api, default_changed=True)
    docker.assert_not_called()

    paused["lifecycleState"] = "ready"
    paused["status"] = "idle"
    managed_models.reconcile(directory, {"companyId": "c"}, api, default_changed=True)
    assert dashboard.writes(docker)[-1]["config"]["model"]["default"] == "review-model"


def test_reconcile_continues_past_not_ready_identity_and_reports_it(
    tmp_path, monkeypatch
):
    routes = {
        "default": {"name": "local", "port": 11434},
        "review": {"name": "review-model", "port": 4000},
    }
    directory = team_directory(tmp_path, routes, {}, {})
    (directory / team.POLICY).write_text('{"companyId": "c"}')
    pending = managed(
        "pending-id",
        "Pending",
        metadata={"campoModel": "review"},
        lifecycleState="preparing",
    )
    ready = managed("ready-id", "Ready", metadata={"campoModel": "review"})
    api = Mock()
    api.call.return_value = [pending, ready]
    docker = dashboard.install(monkeypatch, managed_models)

    with pytest.raises(RuntimeError, match=r"Pending.*become ready"):
        managed_models.reconcile(
            directory, {"companyId": "c"}, api, default_changed=True
        )

    # The ready identity after the not-ready one is still reconciled.
    writes = dashboard.writes(docker)
    assert [write["profile"] for write in writes] == ["paperclip-ready-id"]
    assert writes[-1]["config"]["model"]["default"] == "review-model"
    applied = json.loads((directory / "managed-models.json").read_text())
    assert applied["ready-id"]
    assert "pending-id" not in applied


def test_a_teammate_paused_during_a_default_change_catches_up_after_the_pause(
    tmp_path, monkeypatch
):
    routes = {"default": {"name": "new-default", "port": 11434}}
    directory = team_directory(tmp_path, routes, {}, {})
    paused = managed("paused-id", "Paused", lifecycleState="paused")
    other = managed("other-id", "Other")
    api = Mock()
    api.call.return_value = [paused, other]
    docker = dashboard.install(monkeypatch, managed_models)

    managed_models.reconcile(directory, {"companyId": "c"}, api, default_changed=True)
    assert [write["profile"] for write in dashboard.writes(docker)] == [
        "paperclip-other-id"
    ]

    # Still paused: later applies leave the profile alone.
    docker.reset_mock()
    managed_models.reconcile(directory, {"companyId": "c"}, api, default_changed=False)
    assert dashboard.writes(docker) == []

    paused["lifecycleState"] = "ready"
    managed_models.reconcile(directory, {"companyId": "c"}, api, default_changed=False)
    writes = dashboard.writes(docker)
    assert [write["profile"] for write in writes] == ["paperclip-paused-id"]
    assert writes[-1]["config"]["model"]["default"] == "new-default"
