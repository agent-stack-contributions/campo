"""Exercise grants from the host request through profile and network updates."""

import json
from unittest.mock import Mock

import pytest

from control_plane.sandbox import (
    hermes_dashboard,
    install,
    lead_access,
    managed_models,
    project_tools,
    settings,
    staffing,
    team,
    tool_delivery,
)
from tests.test_sandbox_internet_access import applied_rules, stage


def agent(identifier, identity=None, role=None):
    return {
        "id": identifier,
        "lifecycleState": "ready",
        "adapterConfig": {"managedProfile": True},
        "metadata": {staffing.IDENTITY: identity, staffing.ROLE: role},
    }


def hosted(port, grants, *, identities=(), openai=True, host="192.168.5.2"):
    return {
        "url": f"http://{host}:{port}/v1",
        "address": [host, port],
        "openai": openai,
        "identities": list(identities),
        "grants": grants,
    }


def test_selectors_are_typed_and_openai_alias_is_per_worker():
    tools = {
        "score": hosted(4000, {"engineer": "score"}, openai=False),
        "pipeline-one": hosted(
            4001, {"nadia": "specific", "engineer": "pool"}, identities=("nadia",)
        ),
        "pipeline-two": hosted(4002, {"engineer": "later", "reviewer": "review"}),
    }
    env = tool_delivery.environment(tools, agent("a", "nadia", "engineer"))
    assert "CAMPO_TOOL_PIPELINE_TWO_KEY" in env
    assert env.pop("CAMPO_TOOL_PIPELINE_TWO_KEY") == "later"
    assert env.pop("CAMPO_TOOL_PIPELINE_TWO_URL") == "http://192.168.5.2:4002/v1"
    assert env == {
        "CAMPO_TOOL_SCORE_URL": "http://192.168.5.2:4000/v1",
        "CAMPO_TOOL_SCORE_KEY": "score",
        "CAMPO_TOOL_PIPELINE_ONE_URL": "http://192.168.5.2:4001/v1",
        "CAMPO_TOOL_PIPELINE_ONE_KEY": "specific",
        "CAMPO_WORKLOAD_BASE_URL": "http://192.168.5.2:4001/v1",
        "CAMPO_WORKLOAD_API_KEY": "specific",
    }
    assert (
        tool_delivery.environment(tools, agent("b", "ben", "engineer"))[
            "CAMPO_WORKLOAD_API_KEY"
        ]
        == "pool"
    )
    assert (
        tool_delivery.environment(tools, agent("c", "cara", "reviewer"))[
            "CAMPO_WORKLOAD_API_KEY"
        ]
        == "review"
    )
    assert tool_delivery.environment(tools, agent("d", None, "engineer")) == {}
    assert tool_delivery.environment(tools, agent("e", "engineer", "nadia")) == {}


def test_host_request_sends_only_tool_keys_and_validated_addresses(
    tmp_path, monkeypatch
):
    key = tmp_path / "key"
    key.write_text("fixture-grant\n")
    key.chmod(0o600)
    monkeypatch.setattr(
        settings,
        "host_settings",
        lambda: {
            "connections": {
                "local": {"port": 4000, "api_key_file": "/never/read/brain-key"},
                "private": {"endpoint": "https://10.2.3.4:4443/v1"},
            }
        },
    )
    config = {
        "project_tools": {
            "llm": {
                "connection": "local",
                "api": "openai",
                "grants": {"lead": str(key)},
            },
            "score": {
                "connection": "private",
                "api": "passthrough",
                "path": "/score",
                "grants": {"lead": str(key)},
            },
        }
    }
    plan = project_tools.delivery_request(config, "model")["hosted_tools"]
    assert plan["llm"] == hosted(
        4000, {"lead": "fixture-grant"}, identities=("lead",)
    ) | {
        "probe": {"api": "openai", "policy": {}},
    }
    assert plan["score"]["url"] == "https://10.2.3.4:4443/score"
    assert str(key) not in json.dumps(plan)
    key.chmod(0o644)
    with pytest.raises(RuntimeError, match="private key file") as error:
        project_tools.delivery_request(config, "model")
    assert "fixture-grant" not in str(error.value)
    assert project_tools.delivery_request(config, "resume") == {}


@pytest.fixture
def sandbox(tmp_path, monkeypatch):
    stage(monkeypatch, tmp_path)
    rules = applied_rules(monkeypatch)
    private = install.PRIVATE
    directory = private / "team"
    directory.mkdir()
    settings.atomic_json(directory / team.POLICY, {"companyId": "company"})
    settings.atomic_json(directory / "organization-seeded.json", {"nadia": "seeded"})
    settings.atomic_json(
        directory / "organization.json",
        {"peers": [{"id": "nadia", "role": "engineer"}]},
    )
    settings.atomic_json(private / "model.json", {"name": "brain", "port": 11434})
    rows = [
        agent("seeded"),
        agent("native", "ben", "engineer"),
        agent("bare", None, "engineer"),
        agent("spoof", "lead", "engineer"),
    ]
    api = Mock()
    api.call.side_effect = lambda path: rows if path.endswith("/agents") else []
    monkeypatch.setattr(team, "paperclip_owner", lambda *_: api)
    monkeypatch.setattr(managed_models, "slot_for", lambda _, row: {"id": row["id"]})
    monkeypatch.setattr(hermes_dashboard, "gateway_stop", Mock())
    monkeypatch.setattr(hermes_dashboard, "gateway_start", Mock())
    monkeypatch.setattr(managed_models, "wait_for_gateway_exit", Mock())
    dashboard, lead = Mock(return_value=[]), Mock(return_value="false")
    monkeypatch.setattr(hermes_dashboard, "call", dashboard)
    monkeypatch.setattr(lead_access, "profile_env", lead)
    return private, directory, rules, dashboard, lead


def test_reapply_rotates_and_clears_grants_and_closes_only_unused_ports(sandbox):
    private, directory, rules, dashboard, lead = sandbox
    llm = hosted(
        4000, {"engineer": "fixture-pool", "lead": "fixture-lead"}, identities=("lead",)
    )
    score = hosted(
        4100,
        {"nadia": "fixture-score"},
        identities=("nadia",),
        openai=False,
        host="10.2.3.4",
    )
    tool_delivery.reconcile(private, {"hosted_tools": {"llm": llm, "score": score}})
    calls = dashboard.call_args_list
    assert [entry.args[1] for entry in calls] == [
        "paperclip-seeded",
        "paperclip-native",
    ]
    assert "fixture-score" not in str(calls[1])
    assert "fixture-lead" not in str(calls)
    assert lead.call_args.args[0]["CAMPO_WORKLOAD_API_KEY"] == "fixture-lead"
    assert "192.168.5.2 tcp dport 4000 return" in rules[-1]
    assert "10.2.3.4 tcp dport 4100 return" in rules[-1]
    assert "tcp dport 4001" not in rules[-1]
    assert "fixture-" not in rules[-1]
    assert "fixture-" not in (directory / tool_delivery.WORKERS).read_text()
    assert (private / tool_delivery.PLAN).stat().st_mode & 0o777 == 0o600

    dashboard.reset_mock()
    tool_delivery.reconcile(private, {"hosted_tools": {"llm": llm, "score": score}})
    dashboard.assert_not_called()

    # Keep the lead grant and its shared port; drop the worker grants and score port.
    llm["grants"] = {"lead": "fixture-rotated"}
    tool_delivery.reconcile(private, {"hosted_tools": {"llm": llm}})
    calls = dashboard.call_args_list
    assert [entry.args[1] for entry in calls] == [
        "paperclip-seeded",
        "paperclip-native",
    ]
    for entry in calls:
        deletes = entry.args[2]
        assert all(
            call["method"] == "DELETE" and call["allowMissing"] for call in deletes
        )
        names = {call["body"]["key"] for call in deletes}
        assert {
            "CAMPO_TOOL_LLM_KEY",
            "CAMPO_TOOL_LLM_URL",
            *project_tools.WORKLOAD_ENV,
        } <= names
        assert ("CAMPO_TOOL_SCORE_KEY" in names) == (
            entry.args[1] == "paperclip-seeded"
        )
    assert lead.call_args.args[0]["CAMPO_WORKLOAD_API_KEY"] == "fixture-rotated"
    assert "tcp dport 4000 return" in rules[-1]
    assert "tcp dport 4100" not in rules[-1]

    tool_delivery.reconcile(private, {})
    assert set(lead.call_args.args[0].values()) == {None}
    assert not (private / tool_delivery.PLAN).exists()
    assert "tcp dport 4000" not in rules[-1]
    assert "tcp dport 11434 return" in rules[-1]


def test_interrupted_dashboard_write_is_cleared_on_next_apply(sandbox):
    private, _, rules, dashboard, _ = sandbox
    dashboard.side_effect = RuntimeError("write interrupted")
    with pytest.raises(RuntimeError, match="write interrupted"):
        tool_delivery.reconcile(
            private, {"hosted_tools": {"llm": hosted(4000, {"engineer": "fixture"})}}
        )
    dashboard.side_effect = None
    dashboard.reset_mock()
    tool_delivery.reconcile(private, {})
    (_, profile, deletes), _ = dashboard.call_args
    assert profile == "paperclip-seeded"
    assert {call["body"]["key"] for call in deletes} == {
        *project_tools.tool_env("llm"),
        *project_tools.WORKLOAD_ENV,
    }
    assert "tcp dport 4000" not in rules[-1]


def test_staffing_uses_saved_grants_for_new_hires(sandbox):
    private, directory, _, dashboard, _ = sandbox
    settings.atomic_json(
        private / tool_delivery.PLAN,
        {"llm": hosted(4000, {"engineer": "fixture-pool"})},
    )
    staffing._push_profile_settings(
        directory, agent("new", "new-hire", "engineer"), {"identity": "new-hire"}
    )
    (_, profile, writes), _ = dashboard.call_args
    assert profile == "paperclip-new"
    assert {write["body"]["key"] for write in writes} == {
        *project_tools.tool_env("llm"),
        *project_tools.WORKLOAD_ENV,
    }
    assert all(
        write["method"] == "PUT" and write["path"] == "/api/env" for write in writes
    )


def test_key_rotation_updates_worker_without_changing_brain_config(sandbox):
    private, _, _, dashboard, _ = sandbox
    llm = hosted(4000, {"engineer": "fixture-before"})
    tool_delivery.reconcile(private, {"hosted_tools": {"llm": llm}})
    dashboard.reset_mock()
    llm["grants"]["engineer"] = "fixture-after"
    tool_delivery.reconcile(private, {"hosted_tools": {"llm": llm}})
    assert dashboard.call_count == 2
    for entry in dashboard.call_args_list:
        writes = entry.args[2]
        assert all(write["path"] == "/api/env" for write in writes)
        assert {
            write["body"]["value"]
            for write in writes
            if write["body"]["key"].endswith("_KEY")
        } == {"fixture-after"}


def test_subscription_marker_is_grant_scoped():
    tool = hosted(4000, {"engineer": "fixture"}, openai=False)
    tool["probe"] = {"api": "subscription"}
    tools = {"my-codex": tool}
    assert tool_delivery.environment(tools, agent("a", "nadia", "engineer")) == {
        "CAMPO_TOOL_MY_CODEX_URL": tool["url"],
        "CAMPO_TOOL_MY_CODEX_KEY": "fixture",
        "CAMPO_TOOL_MY_CODEX_API": "subscription",
    }
    assert not tool_delivery.environment(tools, agent("b", "ben", "reviewer"))
