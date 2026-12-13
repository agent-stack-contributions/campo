"""Check Codex delivery, revocation and pin checks without a package network."""

import json
import os
import shutil
from subprocess import CompletedProcess
from unittest.mock import Mock

import pytest

from control_plane.sandbox import (
    codex_profile,
    doctor_tools,
    hermes_dashboard,
    managed_models,
    project_tools,
    tool_delivery,
)
from tests.test_hosted_tool_checks import KEY, run_worker
from tests.test_sandbox_tool_delivery import agent, hosted

PIN = "0.170.0"
SPEC = {
    "api": "subscription",
    "models": ["model-pin"],
    "package": f"npm:@openai/codex@{PIN}",
    "url": "http://10.0.0.2:4001/v1",
    "key_var": "CAMPO_TOOL_CODEX_KEY",
}


def fake_npm(path, action, *args):
    package = codex_profile.PACKAGE
    version = json.loads((path / "package.json").read_text())["dependencies"][package]
    if action == "install":
        assert args == ("--package-lock-only",)
        (path / "package-lock.json").write_text(
            json.dumps(
                {
                    "packages": {
                        "": {"dependencies": {package: version}},
                        "node_modules/" + package: {
                            "version": version,
                            "integrity": "sha512-test",
                        },
                    }
                }
            )
        )
    else:
        assert action == "ci"
        assert codex_profile.lock_matches(path / "package-lock.json", version)
        pkg = path / "node_modules" / package
        pkg.mkdir(parents=True)
        (pkg / "package.json").write_text(json.dumps({"version": version}))
        binary = path / "node_modules/.bin/codex"
        binary.parent.mkdir()
        binary.write_text(f"#!/bin/sh\nprintf '%s\\n' 'codex-cli {version}'\n")
        binary.chmod(0o700)


@pytest.fixture
def npm(mock_npm_uid, monkeypatch):
    mock = Mock(side_effect=fake_npm)
    monkeypatch.setattr(codex_profile, "npm", mock)
    return mock


@pytest.fixture
def mock_npm_uid(monkeypatch):
    monkeypatch.setattr(os, "getuid", lambda: 21001)


def test_exact_lock_install_repair_repin_and_revoke(tmp_path, npm):
    root = tmp_path / codex_profile.ROOT
    path = root / "codex"
    codex_profile.apply(tmp_path, {"codex": SPEC})
    assert [row.args[1] for row in npm.call_args_list] == ["install", "ci"]
    assert codex_profile.checked_version(path, SPEC)
    assert codex_profile.configured(path, SPEC)
    assert KEY not in (path / "config/config.toml").read_text()
    npm.reset_mock()
    codex_profile.apply(tmp_path, {"codex": SPEC})
    npm.assert_not_called()
    (path / "node_modules/.bin/codex").unlink()
    assert not codex_profile.checked_version(path, SPEC)
    codex_profile.apply(tmp_path, {"codex": SPEC})
    assert [row.args[1] for row in npm.call_args_list] == ["ci"]
    repin = SPEC | {"package": "npm:@openai/codex@0.169.0"}
    codex_profile.apply(tmp_path, {"codex": repin})
    assert codex_profile.checked_version(path, repin)
    assert not codex_profile.checked_version(path, SPEC)
    codex_profile.apply(tmp_path, {})
    assert not root.exists()


def test_registry_policy_and_safe_diagnostic(tmp_path, monkeypatch):
    subprocess = Mock(
        return_value=CompletedProcess([], 1, "", "ETARGET fixture-private")
    )
    monkeypatch.setattr(
        "control_plane.sandbox.codex_profile.subprocess.run", subprocess
    )
    monkeypatch.setattr(shutil, "which", lambda _: "/usr/bin/npm")
    monkeypatch.setenv("npm_config_registry", "https://proxy.invalid/npm")
    monkeypatch.setenv("npm_config_min_release_age", "3")
    monkeypatch.setenv("npm_config_ignore_scripts", "false")
    with pytest.raises(RuntimeError, match="missing or too new") as error:
        codex_profile.npm(tmp_path, "ci")
    (command,) = subprocess.call_args.args
    assert "--ignore-scripts" in command
    assert "--omit-lockfile-registry-resolved" in command
    env = subprocess.call_args.kwargs["env"]
    assert env["npm_config_registry"] == "https://proxy.invalid/npm"
    assert env["npm_config_min_release_age"] == "3"
    assert "npm_config_ignore_scripts" not in env
    assert "fixture-private" not in str(error.value)


def plan(grants):
    return {
        "codex": hosted(4001, grants, openai=False, host="10.0.0.2") | {"probe": SPEC}
    }


def test_only_granted_uid_gets_install_and_failed_cleanup_retries(
    tmp_path, monkeypatch
):
    apply = Mock()
    restart = Mock()
    monkeypatch.setattr(tool_delivery, "apply_cli", apply)
    monkeypatch.setattr(managed_models, "restart_with", restart)
    monkeypatch.setattr(managed_models, "slot_for", lambda *_: {})
    monkeypatch.setattr(hermes_dashboard, "slot_container", lambda _: "worker-cid")
    monkeypatch.setattr(hermes_dashboard, "slot_uid", lambda _: "21001")
    worker = agent("a", "engineer-a", "engineer")
    tool_delivery.apply_worker(
        tmp_path, agent("b", None, "engineer"), plan({"engineer": KEY})
    )
    apply.assert_not_called()
    tool_delivery.apply_worker(tmp_path, worker, plan({"engineer": KEY}))
    apply.assert_called_once_with("worker-cid", "21001", "paperclip-a", {"codex": SPEC})
    assert KEY not in str(apply.call_args)
    apply.side_effect = RuntimeError("install interruption")
    with pytest.raises(RuntimeError, match="interruption"):
        tool_delivery.apply_worker(tmp_path, worker, {})
    apply.side_effect = None
    tool_delivery.apply_worker(tmp_path, worker, {})
    assert apply.call_args.args[-1] == {}
    assert restart.call_args.args[-1]["clearEnv"] == [
        "CAMPO_TOOL_CODEX_API",
        "CAMPO_TOOL_CODEX_KEY",
        "CAMPO_TOOL_CODEX_URL",
    ]
    assert json.loads((tmp_path / tool_delivery.WORKERS).read_text()) == {}


def test_doctor_checks_pin_config_and_revoked_slot(tmp_path, npm, monkeypatch, capsys):
    url = "http://127.0.0.1:4001/v1"
    tools = plan({"engineer": KEY})
    tools["codex"]["url"] = url
    payload = doctor_tools.payload(tools, agent("a", "eng-a", "engineer"))
    env = {
        "CAMPO_TOOL_CODEX_API": "subscription",
        "CAMPO_TOOL_CODEX_KEY": KEY,
        "CAMPO_TOOL_CODEX_URL": url,
    }
    codex_profile.apply(tmp_path, {"codex": SPEC | {"url": url}})
    # Use a fixed read-only gateway response, while running the worker's real CLI check.
    source = doctor_tools.worker_source().replace(
        'status, _ = request(origin + "/", read=False)', "status = 404"
    )
    monkeypatch.setattr(doctor_tools, "worker_source", lambda: source)
    assert run_worker(monkeypatch, tmp_path, capsys, payload, env) == []
    conf = tmp_path / codex_profile.ROOT / "codex/config/config.toml"
    conf.write_text("model = 'other'\n")
    assert (
        "gateway settings" in run_worker(monkeypatch, tmp_path, capsys, payload, env)[0]
    )
    (conf.parents[1] / "package-lock.json").write_text("{}")
    assert "npm pin" in run_worker(monkeypatch, tmp_path, capsys, payload, env)[0]
    ungranted = doctor_tools.payload(tools, {})
    assert "Unexpected" in run_worker(monkeypatch, tmp_path, capsys, ungranted, {})[0]
    codex_profile.apply(tmp_path, {})
    assert run_worker(monkeypatch, tmp_path, capsys, ungranted, {}) == []


def test_quota_group_matches_brain_route_and_responses_gateway():
    tool = {"kind": "cli", "connection": "subscription", "quota_group": "shared"}
    route = {
        "name": "brain",
        "port": 4001,
        "transport": "responses",
        "quota_group": "shared",
    }
    cfg = {"project_tools": {"codex": tool}, "model": route}
    connections = {"subscription": {"port": 4001, "transport": "responses"}}
    project_tools.check_quota(cfg, connections)
    for diff in (
        {"quota_group": "other"},
        {"port": 4002},
        {"transport": "chat_completions"},
    ):
        with pytest.raises(ValueError, match="must share"):
            project_tools.check_quota(cfg | {"model": route | diff}, connections)
    del tool["quota_group"]
    project_tools.check_quota(cfg | {"model": None}, connections)
    with pytest.raises(ValueError, match="Responses API connection"):
        project_tools.check_quota(
            cfg, {"subscription": {"port": 4001, "transport": "chat_completions"}}
        )
