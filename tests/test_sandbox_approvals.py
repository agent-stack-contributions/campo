"""The sandbox's agents run unattended unless the operator asks for approvals."""

import json
from unittest.mock import Mock

import pytest

from control_plane.sandbox import approvals, install, settings, team
from tests import dashboard_fixture as dashboard
from tests.test_sandbox_model_selection import managed_agent, write_json

REVISION = "a" * 40


def load(tmp_path, text):
    path = tmp_path / "sandbox.yml"
    path.write_text(f"revision: {REVISION}\n{text}")
    return settings.load(path, default_revision=lambda: REVISION)


@pytest.mark.parametrize(
    ("text", "mode"),
    [("agent_approvals: off\n", "off"), ("agent_approvals: smart\n", "smart")],
)
def test_the_sandbox_yaml_selects_an_approval_mode(tmp_path, text, mode):
    # YAML reads a bare off as false.
    assert load(tmp_path, text)["agent_approvals"] == mode


def test_without_a_setting_agents_run_unattended(tmp_path):
    assert "agent_approvals" not in load(tmp_path, "")
    assert approvals.mode(tmp_path) == approvals.DEFAULT == "off"


def test_an_unknown_approval_mode_is_refused(tmp_path):
    with pytest.raises(ValueError, match="off, smart or manual"):
        load(tmp_path, "agent_approvals: auto\n")


def test_new_hires_get_the_saved_mode(tmp_path, monkeypatch):
    monkeypatch.setattr(install, "PRIVATE", tmp_path)
    approvals.save(tmp_path, "manual")
    config = install.team_profile_config({"name": "local", "port": 11434}, None)
    assert config["approvals"] == {"mode": "manual"}


def fixture_team(tmp_path, monkeypatch, agents):
    directory = tmp_path / "team"
    directory.mkdir()
    write_json(directory / team.REGISTRY, [team.slot_entry((11001, 18642, 18643))])
    policy = {"companyId": "c", "profileConfig": {"approvals": {"timeout": 60}}}
    write_json(directory / team.POLICY, policy)
    api = Mock()
    api.call.return_value = agents
    docker = dashboard.install(monkeypatch)
    return directory, policy, api, docker


def updates(docker):
    return [
        {"profile": view["profile"], "mode": view["config"]["approvals"]["mode"]}
        for view in dashboard.writes(docker)
    ]


def test_current_teammates_get_the_mode_once(tmp_path, monkeypatch):
    stopped = managed_agent("old-id", "Former") | {"lifecycleState": "terminated"}
    outside = {"id": "x", "name": "Outside", "lifecycleState": "ready"}
    agents = [managed_agent("eng-id", "Engineering"), stopped, outside]
    directory, policy, api, docker = fixture_team(tmp_path, monkeypatch, agents)

    approvals.apply_team(directory, policy, api, "off")
    approvals.apply_team(directory, policy, api, "off")
    assert [(u["profile"], u["mode"]) for u in updates(docker)] == [
        ("paperclip-eng-id", "off")
    ]
    saved = json.loads((directory / team.POLICY).read_text())
    assert saved["profileConfig"]["approvals"] == {"timeout": 60, "mode": "off"}

    approvals.apply_team(directory, policy, api, "manual")
    assert updates(docker)[-1]["mode"] == "manual"


def test_a_teammate_that_is_not_ready_holds_the_change(tmp_path, monkeypatch):
    hiring = managed_agent("eng-id", "Engineering") | {"lifecycleState": "starting"}
    directory, policy, api, docker = fixture_team(tmp_path, monkeypatch, [hiring])
    with pytest.raises(RuntimeError, match="Wait for Engineering"):
        approvals.apply_team(directory, policy, api, "off")
    docker.assert_not_called()
