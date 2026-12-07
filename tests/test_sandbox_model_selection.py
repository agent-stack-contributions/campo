"""Model choices stay with the sandbox and retain their connection boundaries."""

import json
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest

from campo_app.sandbox import install, lifecycle, managed_models, models, settings, team

ROOT = Path(__file__).resolve().parents[1]
REVISION = "a" * 40


def write_json(path, data):
    path.write_text(json.dumps(data))
    return path


def test_shipped_mixed_model_example_resolves_and_saves(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    host = tmp_path / "campo" / "host.yml"
    host.parent.mkdir()
    host.write_bytes((ROOT / "examples/sandbox/model-connections.yml").read_bytes())
    sandbox = tmp_path / "work.yml"
    sandbox.write_bytes((ROOT / "examples/sandbox/mixed-models.yml").read_bytes())

    applied = settings.load(sandbox, default_revision=lambda: REVISION)
    local, reviewer = applied["model"], applied["agent_models"]["review"]
    assert (local["name"], local["port"]) == ("your-local-model", 11434)
    assert reviewer == {
        "name": "gpt-6.2-sol",
        "port": 4000,
        "api_key_file": str(host.parent / "private/codex.key"),
        "transport": "responses",
        "reasoning_effort": "medium",
    }
    write_json(
        host, {"connections": {"local": {"port": 11435}, "codex": {"port": 4001}}}
    )
    assert settings.applied(applied) == applied
    resolved = settings.load(sandbox, default_revision=lambda: REVISION)
    assert resolved["model"]["port"] == 11435
    assert resolved["agent_models"]["review"]["reasoning_effort"] == "medium"


def test_replacing_the_port_keeps_the_host_and_needs_an_explicit_key(tmp_path):
    connections = {
        "gateway": {
            "endpoint": "https://192.168.10.2:4000/v1",
            "api_key_file": str(tmp_path / "shared.key"),
        }
    }
    choice = {"connection": "gateway", "name": "model", "context_window": 131072}
    replacement = models.resolve_model(choice | {"port": 4010}, tmp_path, connections)
    assert replacement["endpoint"] == "https://192.168.10.2:4010/v1"
    assert "api_key_file" not in replacement
    local_key = models.resolve_model(
        choice | {"api_key_file": "sandbox.key"}, tmp_path, connections
    )
    assert local_key["api_key_file"] == str(tmp_path / "sandbox.key")
    assert local_key["context_window"] == 131072


@pytest.mark.parametrize(
    "choice",
    [
        {"endpoint": "http://8.8.8.8/v1"},
        {"endpoint": "https://192.168.1.1:443/v1?query=1"},
        {"endpoint": "http://192.168.1.2:4000/v1", "api_key_file": "private.key"},
        {"port": 4000, "reasoning_effort": "extra"},
        {"port": 4000, "context_window": True},
        {"port": 4000, "context_window": 32768},
    ],
)
def test_invalid_or_unadmitted_model_routes_are_refused(tmp_path, choice):
    with pytest.raises(
        ValueError, match=r"model endpoint|model\.context_window|HTTPS|reasoning effort"
    ):
        models.resolve_model({"name": "model"} | choice, tmp_path, {})


def test_one_key_per_route_reaches_preflight_and_guest_stdin(tmp_path, monkeypatch):
    key = tmp_path / "review.key"
    key.write_text("fixture-bearer")
    key.chmod(0o600)
    config: dict[str, Any] = {
        "model": {"name": "chat", "port": 11434},
        "agent_models": {
            "review": {"name": "reasoner", "port": 4000, "api_key_file": str(key)}
        },
    }
    probe = Mock()
    monkeypatch.setattr(lifecycle, "check_host_model", probe)
    keys = lifecycle.preflight_models(config)
    assert [call.args for call in probe.call_args_list] == [
        ("chat", 11434, None),
        ("reasoner", 4000, "fixture-bearer"),
    ]
    assert keys == {"default": None, "review": "fixture-bearer"}
    assert "api_key_file" not in models.public(config["agent_models"]["review"])
    lab = Mock()
    lifecycle.activate(lab, config, "model", keys)
    lab.manage.assert_called_once_with(
        config, "model", key=None, model_keys={"review": "fixture-bearer"}
    )


def test_native_render_preserves_other_settings_and_keeps_context_on_profile():
    config: dict[str, Any] = {
        "agent": {"max_turns": 80},
        "providers": {"other": {"api": "https://external.invalid"}},
        "model": {"api_key": "old-value", "context_length": 1000},
    }
    route = {
        "name": "selected",
        "endpoint": "https://192.168.1.10:4000/v1",
        "transport": "responses",
        "context_window": 131072,
        "reasoning_effort": "medium",
    }
    native = models.render(config, route, models.ASSIGNED_KEY_ENV, guest=True)
    assert native["agent"] == {"max_turns": 80, "reasoning_effort": "medium"}
    assert native["model"]["context_length"] == 131072
    assert "api_key" not in native["model"]
    assert native["providers"][models.PROVIDER] == {
        "name": models.PROVIDER,
        "api": route["endpoint"],
        "api_mode": "codex_responses",
        "key_env": models.ASSIGNED_KEY_ENV,
    }
    assert native["providers"]["other"] == config["providers"]["other"]
    assert config["model"]["context_length"] == 1000


def test_model_firewall_only_admits_selected_private_addresses(tmp_path):
    write_json(
        tmp_path / "model-routes.json",
        {
            "default": {"port": 4000},
            "review": {"endpoint": "https://192.168.1.2:4043/v1"},
        },
    )
    routes = install.model_ports(tmp_path, None)
    rules = install.add_model_routes(
        (ROOT / "campo_app/sandbox/offline.nft").read_text(), routes
    )
    output, forward = rules.split("chain forward", 1)
    assert not any(host in output for host, _ in routes)
    assert routes == {("192.168.5.2", 4000), ("192.168.1.2", 4043)}
    assert all(
        f"ip daddr {host} tcp dport {port} return" in forward for host, port in routes
    )
    assert (
        'iifname { "campo-model", "campo-team" } oifname @uplinks counter reject'
        in forward
    )


@pytest.mark.parametrize("after_failure", [None, "retry", "revert"])
def test_apply_updates_only_the_seeded_identity_and_retains_its_binding(
    tmp_path, monkeypatch, after_failure
):
    directory = tmp_path / "team"
    directory.mkdir()
    slot = team.slot_entry((11001, 18642, 18643))
    write_json(directory / team.REGISTRY, [slot])
    write_json(directory / "organization-seeded.json", {"review": "review-id"})
    model = {"name": "private-review", "port": 4000}
    default = {"name": "local", "port": 11434}
    write_json(tmp_path / "model-routes.json", {"default": default, "review": model})
    write_json(tmp_path / "model-keys.json", {"review": "review-key"})
    profile = {
        "id": "review-id",
        "name": "Review",
        "lifecycleState": "ready",
        "adapterConfig": {
            "managedProfile": True,
            "expectedProfile": "paperclip-review-id",
            "apiBaseUrl": "http://127.0.0.1:18642/p/paperclip-review-id",
        },
    }
    api, docker = Mock(), Mock()
    api.call.return_value = [
        profile,
        profile | {"id": "other-id", "metadata": {"campoSeedRole": "review"}},
    ]
    monkeypatch.setattr(managed_models, "docker", docker)
    monkeypatch.setattr(managed_models, "container", lambda *_: "fixture")
    if after_failure is not None:
        docker.side_effect = RuntimeError("PUT /api/config returned HTTP 503")
        with pytest.raises(RuntimeError, match="HTTP 503"):
            managed_models.reconcile(
                directory, {"companyId": "c"}, api, default_changed=False
            )
        # The first call stops the gateway; the next one reads the gateway log.
        failed_payload = json.loads(docker.call_args_list[0].kwargs["data"])
        assert failed_payload["phase"] == "stop"
        marker = directory / "managed-models.json"
        assert json.loads(marker.read_text()) == {"review-id": None}
        docker.reset_mock(side_effect=True)
        if after_failure == "revert":
            write_json(tmp_path / "model-routes.json", {"default": default})
        managed_models.reconcile(
            directory, {"companyId": "c"}, api, default_changed=False
        )
        assert docker.call_count == 3
        recovered = json.loads(docker.call_args.kwargs["data"])
        assert recovered["profile"] == failed_payload["profile"]
        if after_failure == "retry":
            assert recovered == failed_payload | {"phase": "start"}
        else:
            assert recovered["key"] is None
            assert recovered["config"]["model"]["default"] == "local"
        assert json.loads(marker.read_text())["review-id"] is not None
        return

    for _ in range(2):
        managed_models.reconcile(
            directory, {"companyId": "c"}, api, default_changed=False
        )
    payload = json.loads(docker.call_args.kwargs["data"])
    assert docker.call_count == 3
    assert payload["profile"] == "paperclip-review-id"
    assert payload["key"] == "review-key"
    assert payload["config"]["model"]["key_env"] == models.ASSIGNED_KEY_ENV
    assert "review-key" not in (directory / "managed-models.json").read_text()

    write_json(tmp_path / "model-routes.json", {"default": default})
    managed_models.reconcile(directory, {"companyId": "c"}, api, default_changed=False)
    changed = json.loads(docker.call_args.kwargs["data"])
    assert changed["profile"] == payload["profile"]
    assert changed["key"] is None
    assert changed["config"]["model"]["default"] == "local"


def test_restart_waits_for_the_old_gateway_process_before_starting(monkeypatch):
    docker = Mock()
    monkeypatch.setattr(managed_models, "docker", docker)
    monkeypatch.setattr(managed_models, "container", lambda *_: "fixture")
    slot = team.slot_entry((11001, 18642, 18643))
    managed_models.restart_with(slot, {"profile": "paperclip-review-id"})
    stop, wait, start = docker.call_args_list
    assert json.loads(stop.kwargs["data"])["phase"] == "stop"
    # A start sent while the stopped process still exits is undone by s6.
    assert wait.args[-5:] == (
        "/command/s6-svwait",
        "-D",
        "-t",
        managed_models.GATEWAY_EXIT_WAIT_MS,
        "/run/hermes-service/gateway-paperclip-review-id",
    )
    assert json.loads(start.kwargs["data"])["phase"] == "start"

    docker.reset_mock()
    docker.side_effect = [None, RuntimeError("exec failed with exit 1"), None]
    with pytest.raises(RuntimeError, match="did not exit after its stop"):
        managed_models.restart_with(slot, {"profile": "paperclip-review-id"})
    assert docker.call_count == 2


def test_busy_team_fails_before_profile_changes():
    api = Mock()
    api.call.return_value = [{"id": "active-run"}]
    with pytest.raises(RuntimeError, match="active Paperclip runs"):
        managed_models.require_idle(api, "team")
    api.call.assert_called_once_with("/api/companies/team/live-runs")


def test_board_secretary_model_needs_the_board(tmp_path):
    conf: dict[str, Any] = {
        "models": {"local": {"name": "local", "port": 11434}},
        "default_model": "local",
        "agent_models": {models.SECRETARY: "local"},
    }
    with pytest.raises(ValueError, match="board-secretary"):
        models.model_plan(conf, tmp_path)
    plan = models.model_plan(conf | {"board": True}, tmp_path)
    assert plan["agent_models"][models.SECRETARY]["name"] == "local"


def test_secretary_model_reaches_only_the_recorded_secretary(tmp_path, monkeypatch):
    directory = tmp_path / "team"
    directory.mkdir()
    write_json(directory / team.REGISTRY, [team.slot_entry((11001, 18642, 18643))])
    write_json(directory / "organization-seeded.json", {})
    write_json(directory / "board-secretary.json", {models.SECRETARY: "secretary-id"})
    route = {"name": "notes", "port": 4000}
    write_json(
        tmp_path / "model-routes.json",
        {"default": {"name": "local", "port": 11434}, models.SECRETARY: route},
    )
    write_json(tmp_path / "model-keys.json", {models.SECRETARY: "notes-key"})
    secretary = {
        "id": "secretary-id",
        "name": "Board Secretary",
        "lifecycleState": "ready",
        "metadata": {"campoSeedRole": models.SECRETARY},
        "adapterConfig": {
            "managedProfile": True,
            "expectedProfile": "paperclip-secretary-id",
            "apiBaseUrl": "http://127.0.0.1:18642/p/paperclip-secretary-id",
        },
    }
    # Another agent carrying the Secretary's marker keeps the default model.
    impostor = secretary | {"id": "other-id", "name": "Other"}
    api, docker = Mock(), Mock()
    api.call.return_value = [secretary, impostor]
    monkeypatch.setattr(managed_models, "docker", docker)
    monkeypatch.setattr(managed_models, "container", lambda *_: "fixture")
    managed_models.reconcile(directory, {"companyId": "c"}, api, default_changed=False)
    payloads = [
        json.loads(call.kwargs["data"])
        for call in docker.call_args_list
        if "data" in call.kwargs
    ]
    assert {payload["profile"] for payload in payloads} == {"paperclip-secretary-id"}
    assert payloads[-1]["key"] == "notes-key"
    assert payloads[-1]["config"]["model"]["default"] == "notes"

    # Removing the board-secretary choice returns the Secretary to the default model.
    docker.reset_mock()
    write_json(
        tmp_path / "model-routes.json", {"default": {"name": "local", "port": 11434}}
    )
    write_json(tmp_path / "model-keys.json", {})
    managed_models.reconcile(directory, {"companyId": "c"}, api, default_changed=False)
    reset = [
        json.loads(call.kwargs["data"])
        for call in docker.call_args_list
        if "data" in call.kwargs
    ]
    assert {payload["profile"] for payload in reset} == {"paperclip-secretary-id"}
    assert reset[-1]["key"] is None
    assert reset[-1]["config"]["model"]["default"] == "local"
    applied = json.loads((directory / "managed-models.json").read_text())
    assert set(applied) == {"secretary-id"}
