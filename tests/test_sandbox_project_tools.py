"""Hosted tool settings fail closed and store grant paths, never key contents."""

import json
from pathlib import Path
from typing import Any

import pytest
from jsonschema import Draft202012Validator

from control_plane.sandbox import (
    lifecycle,
    project_tools,
    settings,
    state,
    tool_preflight,
    tool_probe,
)
from tests.test_sandbox_lifecycle import OLD, lab  # noqa: F401 (fixture)
from tests.test_sandbox_state import M2

SCHEMA = (
    Path(__file__).resolve().parents[1] / "config/schemas/project-tools.schema.json"
)
OPENAI: dict[str, Any] = {
    "kind": "http",
    "api": "openai",
    "connection": "workload",
    "models": ["pipeline/model"],
    "expect": {"max_budget_usd": 2.5, "max_parallel_requests": 2},
    "grants": {"lead": "./private/llm.key"},
}
PASSTHROUGH = OPENAI | {
    "api": "passthrough",
    "path": "/decision",
    "check": {"method": "GET", "path": "/decision/health"},
}
del PASSTHROUGH["models"]
CODEX = {
    "kind": "cli",
    "connection": "chatgpt",
    "package": "npm:@openai/codex@1.2.3-beta.1",
    "command": "codex",
    "models": ["example-model"],
    "expect": {"max_parallel_requests": 1},
    "quota_group": "shared-account",
    "grants": {"lead": "../tool-keys/codex.key"},
}


def test_valid_tool_shapes_match_schema(tmp_path):
    schema = json.loads(SCHEMA.read_text())
    Draft202012Validator.check_schema(schema)
    tools = {"pipeline-llm": OPENAI, "decision": PASSTHROUGH, "codex": CODEX}
    validator = Draft202012Validator(schema)
    validator.validate(tools)
    canonical = project_tools.parse(tools, tmp_path, {})
    validator.validate(canonical)
    assert list(canonical) == list(tools)
    assert canonical["pipeline-llm"]["grants"] == {
        "lead": str(tmp_path / "private/llm.key"),
    }


@pytest.mark.parametrize(
    "tools",
    [
        None,
        [],
        {"pipeline_llm": OPENAI},
        {"llm": OPENAI | {"kind": "tcp"}},
        {"llm": OPENAI | {"connection": "https://example.com/v1"}},
        {"llm": OPENAI | {"endpoint": "https://example.com/v1"}},
        {"llm": OPENAI | {"OPENAI_API_KEY": "inline-sentinel"}},
        {"llm": OPENAI | {"env": {"OPENAI_BASE_URL": "inline-sentinel"}}},
        {"llm": OPENAI | {"models": []}},
        {"llm": OPENAI | {"models": ["same", "same"]}},
        {"llm": OPENAI | {"expect": {"max_parallel_requests": 1}}},
        {"llm": OPENAI | {"expect": {"max_parallel_requests": 1, "max_budget_usd": 0}}},
        {
            "llm": OPENAI
            | {"expect": {"max_parallel_requests": True, "max_budget_usd": 1}}
        },
        {"llm": OPENAI | {"grants": {}}},
        {"llm": OPENAI | {"grants": {"default": "./private/key"}}},
        {"llm": OPENAI | {"grants": {"lead": "inline-sentinel"}}},
        {"llm": OPENAI | {"grants": {"lead": {"key": "inline-sentinel"}}}},
        {"llm": OPENAI | {"grants": {"lead": "./private/.."}}},
        {"llm": PASSTHROUGH | {"path": "//example.com/path"}},
        {"llm": PASSTHROUGH | {"path": "/../private"}},
        {"llm": PASSTHROUGH | {"check": {"method": "POST", "path": "/health"}}},
        {"llm": PASSTHROUGH | {"check": {"method": "HEAD", "path": "/health?debug=1"}}},
        {"codex": CODEX | {"package": "npm:@openai/codex@^1.2.3"}},
        {"codex": CODEX | {"command": "bash"}},
        {
            "codex": CODEX
            | {"expect": {"max_budget_usd": 1, "max_parallel_requests": 1}}
        },
    ],
)
def test_schema_and_runtime_reject_invalid_shapes(tmp_path, tools):
    assert not Draft202012Validator(json.loads(SCHEMA.read_text())).is_valid(tools)
    with pytest.raises(ValueError, match=r"(?i)project(?: CLI)?[_ ]tool") as error:
        project_tools.parse(tools, tmp_path, {})
    assert "inline-sentinel" not in str(error.value)


@pytest.mark.parametrize("value", [float("inf"), float("nan"), True])
def test_runtime_refuses_nonfinite_or_boolean_budget(tmp_path, value):
    bad = OPENAI | {"expect": OPENAI["expect"] | {"max_budget_usd": value}}
    with pytest.raises(ValueError, match="positive, finite"):
        project_tools.parse({"llm": bad}, tmp_path, {})


def test_grants_require_declared_staffing_and_ignore_unclassified_workers(tmp_path):
    conf: dict[str, Any] = {
        "organization": {"peers": [{"id": "alice", "role": "engineer"}]}
    }
    refs = {"alice": "./alice.key", "engineer": "./engineer.key"}
    tools = project_tools.parse({"llm": OPENAI | {"grants": refs}}, tmp_path, conf)
    grants = tools["llm"]["grants"]
    alias = project_tools.grant_alias
    assert (
        alias(grants, {"metadata": {"campoIdentity": "alice", "campoRole": "engineer"}})
        == "alice"
    )
    assert alias(grants, {"metadata": {"campoSeedRole": "alice"}}) == "alice"
    assert (
        alias(
            grants, {"metadata": {"campoIdentity": "new-hire", "campoRole": "engineer"}}
        )
        == "engineer"
    )
    assert alias(grants, {"metadata": {"campoRole": "engineer"}}) is None
    assert (
        alias(grants, {"metadata": {"campoIdentity": "*", "campoRole": "engineer"}})
        is None
    )
    assert alias(grants, {"metadata": {"campoIdentity": "reviewer"}}) is None
    for selector in ("unlisted", "board-secretary", "secretary", "peer"):
        tools = {"llm": OPENAI | {"grants": {selector: "./key"}}}
        with pytest.raises(ValueError, match="declared identities or role pools"):
            project_tools.parse(tools, tmp_path, conf)
    conf["board"] = True
    assert project_tools.parse(
        {
            "llm": OPENAI
            | {"grants": {"board-secretary": "./key", "secretary": "./other-key"}}
        },
        tmp_path,
        conf,
    )


def test_environment_contract_has_no_profile_wide_openai_names():
    assert project_tools.tool_env("pipeline-llm") == (
        "CAMPO_TOOL_PIPELINE_LLM_URL",
        "CAMPO_TOOL_PIPELINE_LLM_KEY",
    )
    assert project_tools.WORKLOAD_ENV == (
        "CAMPO_WORKLOAD_BASE_URL",
        "CAMPO_WORKLOAD_API_KEY",
    )


def write_host(tmp_path, connections):
    host = tmp_path / "config/campo/connections.yml"
    host.parent.mkdir(parents=True, exist_ok=True)
    settings.atomic_json(host, {"connections": connections})
    return host


@pytest.mark.parametrize(
    ("connections", "message"),
    [
        ({}, "host connection"),
        ({"workload": {"transport": "responses"}}, "host connection"),
        ({"workload": {"endpoint": "https://8.8.8.8/v1"}}, "loopback or private"),
    ],
)
def test_tool_connection_must_exist_and_use_private_address(
    tmp_path, monkeypatch, connections, message
):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    write_host(tmp_path, connections)
    file = tmp_path / "sandbox.yml"
    settings.atomic_json(file, {"project_tools": {"llm": OPENAI}})
    with pytest.raises(ValueError, match=message):
        settings.load(file, default_revision=lambda: OLD)


def test_applied_grants_survive_state_round_trip_and_are_removed_on_reapply(
    lab,  # noqa: F811
    tmp_path,
    capsys,
    monkeypatch,
):
    v2 = state.v1_to_v2(M2.copy()) | {"state_version": 2}
    migrated = state.migrate(v2)
    assert migrated == v2 | {"state_version": 3, "project_tools": {}}
    assert "project_tools" not in v2
    settings.atomic_json(lab.state, v2 | {"source": lab.release_source(OLD)})
    old_record = lab.state.read_text()
    host = write_host(tmp_path, {"workload": {"endpoint": "https://10.2.3.4:4000/v1"}})
    key = tmp_path / "private/llm.key"
    key.parent.mkdir()
    key.write_text("content-must-not-leave-file")
    key.chmod(0o600)
    file = tmp_path / "sandbox.yml"
    settings.atomic_json(file, {"revision": OLD, "project_tools": {"llm": OPENAI}})

    monkeypatch.setattr(tool_probe, "readiness", lambda *_: None)
    monkeypatch.setattr(tool_preflight, "grant_limits", lambda *_: "project")
    monkeypatch.setattr(tool_probe, "endpoint", lambda *_: None)
    lifecycle.apply(lab, file)
    expected = {"llm": OPENAI | {"grants": {"lead": str(key)}}}
    saved = lab.state.read_text()
    assert json.loads(saved)["project_tools"] == expected
    assert "content-must-not-leave-file" not in saved
    assert lab.state.with_name(lab.state.name + ".v2.bak").read_text() == old_record
    lifecycle.apply(lab, file)
    assert lab.state.read_text() == saved
    host.unlink()
    capsys.readouterr()
    lifecycle.review(lab, None)
    review = capsys.readouterr().out
    assert json.loads(review)["project_tools"] == expected
    assert "content-must-not-leave-file" not in review
    settings.atomic_json(file, {"revision": OLD})
    lifecycle.apply(lab, file)
    assert lab.read()["project_tools"] == {}
    assert "project_tools" not in settings.applied(lab.read())
