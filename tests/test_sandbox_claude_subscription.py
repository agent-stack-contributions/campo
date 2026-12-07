"""A Claude subscription route uses the Hermes DirectSDK plugin behind the host proxy."""

import json
import re
import socket
import threading
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest

from campo_app.sandbox import (
    guest,
    health,
    install,
    lifecycle,
    managed_models,
    models,
    settings,
)

ROOT = Path(__file__).resolve().parents[1]
REVISION = "a" * 40
CLAUDE = {
    "name": "claude-opus-5-5",
    "port": 19440,
    "transport": "claude_subscription",
    "reasoning_effort": "xhigh",
    "context_window": 131072,
}


def test_example_resolves_with_extra_usage_notify(tmp_path):
    applied = settings.load(
        ROOT / "examples/sandbox/claude-subscription.yml",
        default_revision=lambda: REVISION,
    )
    lead = applied["agent_models"]["lead"]
    assert lead["transport"] == models.CLAUDE
    assert lead["extra_usage"] == "notify"
    assert applied["model"]["name"] == "claude-haiku-5-5"
    assert settings.applied(applied) == applied


def test_render_selects_the_plugin_provider_and_proxy():
    config: dict[str, Any] = {
        "plugins": {"enabled": ["zulip"]},
        "providers": {models.PROVIDER: {"api": "http://192.168.5.2:19439/v1"}},
        "model": {"base_url": "http://old/v1", "key_env": "OLD"},
    }
    native = models.render(config, CLAUDE, models.OAUTH_TOKEN_ENV, guest=True)
    assert native["model"] == {
        "default": "claude-opus-5-5",
        "provider": models.CLAUDE_PROVIDER,
        "context_length": 131072,
    }
    assert native["agent"]["reasoning_effort"] == "xhigh"
    assert "providers" not in native
    assert native["plugins"]["enabled"] == ["zulip"]
    assert native["plugins"]["entries"][models.CLAUDE_PROVIDER]["settings"] == {
        "upstream_proxy": "http://192.168.5.2:19440",
        "extra_usage": "notify",
        "claude_code_telemetry": False,
    }
    assert config["plugins"] == {"enabled": ["zulip"]}


def fallback_plan(tmp_path, **override):
    token = tmp_path / "token"
    token.write_text("fixture")
    claude = {
        "port": 19440,
        "transport": "claude_subscription",
        "api_key_file": "token",
    }
    catalog = {
        "opus": claude | {"name": "claude-opus-5-5", "fallback": "sonnet"},
        "sonnet": claude | {"name": "claude-sonnet-5-5"},
        "local": {"name": "local", "port": 11434},
    }
    for alias, value in override.items():
        catalog[alias] = value
    conf = {
        "models": catalog,
        "default_model": "local",
        "agent_models": {"lead": "opus"},
    }
    return models.model_plan(conf, tmp_path)


def hermes_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    """The merge rule of Hermes's PUT /api/config (hermes_cli.config._deep_merge)."""
    result = dict(base)
    for key, value in override.items():
        if isinstance(result.get(key), dict) and isinstance(value, dict):
            result[key] = hermes_merge(result[key], value)
        elif not (isinstance(result.get(key), dict) and value is None):
            result[key] = value
    return result


def hermes_fallback_chain(config: dict[str, Any]) -> list[dict[str, Any]]:
    """Hermes's fallback entries (hermes_cli.fallback_config.get_fallback_chain)."""
    raw = config.get("fallback_model")
    entries = [raw] if isinstance(raw, dict) else raw if isinstance(raw, list) else []
    return [
        e
        for e in entries
        if isinstance(e, dict) and e.get("provider") and e.get("model")
    ]


def test_fallback_uses_the_native_hermes_setting(tmp_path):
    plan = fallback_plan(tmp_path)
    lead = plan["agent_models"]["lead"]
    assert lead["fallback"] == "claude-sonnet-5-5"
    native = models.render({}, lead, models.OAUTH_TOKEN_ENV, guest=True)
    assert native["fallback_model"] == {
        "provider": models.CLAUDE_PROVIDER,
        "model": "claude-sonnet-5-5",
    }
    # Choosing a model without a fallback removes the earlier one.
    cleared = models.render(native, CLAUDE, models.OAUTH_TOKEN_ENV, guest=True)
    assert "fallback_model" not in cleared
    update = managed_models.route_update(CLAUDE, models.OAUTH_TOKEN_ENV)
    assert update["fallback_model"] == []
    saved = hermes_merge(native, update)
    assert hermes_fallback_chain(saved) == []
    # Without the explicit empty list the merge keeps the old fallback.
    update.pop("fallback_model")
    assert hermes_fallback_chain(hermes_merge(native, update)) == [
        native["fallback_model"]
    ]
    # Saved state keeps the fallback when an upgrade compares applied settings.
    saved = {"revision": REVISION, "model": plan["model"]} | plan
    assert settings.applied(saved)["agent_models"]["lead"] == lead
    with pytest.raises(ValueError, match="endpoint model ID"):
        models.saved_route(lead | {"fallback": "bad name"}, tmp_path)


@pytest.mark.parametrize(
    ("override", "message"),
    [
        (
            {"opus": {"name": "claude-opus-5-5", "port": 19440, "fallback": "nope"}},
            "must name another declared model",
        ),
        ({"sonnet": {"name": "local-sonnet", "port": 11434}}, "same port"),
        (
            {
                "sonnet": {
                    "name": "claude-sonnet-5-5",
                    "port": 19441,
                    "transport": "claude_subscription",
                    "api_key_file": "token",
                }
            },
            "same port",
        ),
        (
            {
                "sonnet": {
                    "name": "claude-sonnet-5-5",
                    "port": 19440,
                    "transport": "claude_subscription",
                    "api_key_file": "token",
                    "fallback": "opus",
                }
            },
            "can't name its own",
        ),
    ],
)
def test_fallback_must_share_the_claude_route(tmp_path, override, message):
    with pytest.raises(ValueError, match=message):
        fallback_plan(tmp_path, **override)


def test_single_model_rejects_a_fallback(tmp_path):
    with pytest.raises(ValueError, match="unknown fields"):
        models.model_plan({"model": CLAUDE | {"fallback": "other"}}, tmp_path)


def test_extra_usage_is_validated_and_limited_to_the_claude_route(tmp_path):
    with pytest.raises(ValueError, match="extra_usage must be"):
        models.resolve_model(CLAUDE | {"extra_usage": "spend"}, tmp_path, {})
    with pytest.raises(ValueError, match="claude_subscription only"):
        models.resolve_model(
            {"name": "m", "port": 4000, "extra_usage": "stop"}, tmp_path, {}
        )
    with pytest.raises(ValueError, match="CONNECT proxy"):
        models.resolve_model(
            {k: v for k, v in CLAUDE.items() if k != "port"}
            | {"endpoint": "https://192.168.1.2:3128/v1"},
            tmp_path,
            {},
        )
    # The token stays inside the proxy tunnel, so a LAN proxy over HTTP is fine.
    routed = models.resolve_model(
        {k: v for k, v in CLAUDE.items() if k != "port"}
        | {"endpoint": "http://192.168.1.2:3128/v1", "api_key_file": "token"},
        tmp_path,
        {},
    )
    assert routed["api_key_file"] == str(tmp_path / "token")


def test_token_travels_as_the_plugin_variable(tmp_path, monkeypatch):
    monkeypatch.setattr(install, "PRIVATE", tmp_path)
    (tmp_path / "team").mkdir()
    install.save_team_model_key("fixture-token", CLAUDE)
    assert (tmp_path / "team/model.env").read_text() == (
        "CLAUDE_CODE_OAUTH_TOKEN=fixture-token\n"
    )
    install.save_team_model_key("gateway-key", {"name": "m", "port": 1})
    assert (tmp_path / "team/model.env").read_text() == (
        "CAMPO_MODEL_API_KEY=gateway-key\n"
    )
    assert models.key_env(CLAUDE, models.ASSIGNED_KEY_ENV) == models.OAUTH_TOKEN_ENV


def test_assigned_agent_moves_its_token_to_the_plugin_variable(tmp_path, monkeypatch):
    sent = []
    monkeypatch.setattr(
        managed_models,
        "docker",
        lambda *args, data, reason: sent.append(json.loads(data)),
    )
    monkeypatch.setattr(managed_models, "container", lambda *args: "server")
    monkeypatch.setattr(managed_models, "slot_for", lambda *args: {"port": 1})
    monkeypatch.setattr(managed_models, "wait_for_gateway_exit", lambda *args: None)
    agent = {"id": "a1", "name": "Architecture", "lifecycleState": "ready"}
    managed_models.apply_agent(tmp_path, agent, CLAUDE, "fixture-token", assigned=True)
    request = sent[-1]
    assert request["phase"] == "start"
    assert request["keyEnv"] == models.OAUTH_TOKEN_ENV
    assert request["key"] == "fixture-token"
    assert request["clearEnv"] == [models.ASSIGNED_KEY_ENV]
    assert request["config"]["model"]["provider"] == models.CLAUDE_PROVIDER
    assert request["config"]["model"]["base_url"] is None


def test_lead_env_swaps_the_gateway_key_for_the_token(tmp_path, monkeypatch):
    monkeypatch.setattr(install, "PRIVATE", tmp_path)
    monkeypatch.setattr(install, "STATE", tmp_path / "state")
    (tmp_path / "hermes.env").write_text(
        "API_SERVER_PORT=8642\nCAMPO_MODEL_API_KEY=gateway-key\n"
    )
    monkeypatch.setattr(
        install,
        "run",
        lambda *args, **kwargs: json.dumps({"plugins": {"enabled": ["zulip"]}}),
    )
    vars_: dict[str, Any] = {
        "stack_components": {"hermes": {"roles": [{"profile": "campo-agent"}]}}
    }
    guest.apply_model(vars_, tmp_path, CLAUDE, "fixture-token")
    assert (tmp_path / "hermes.env").read_text() == (
        "API_SERVER_PORT=8642\nCLAUDE_CODE_OAUTH_TOKEN=fixture-token\n"
    )
    role = vars_["stack_components"]["hermes"]["roles"][0]
    assert role["configuration"]["model"]["provider"] == models.CLAUDE_PROVIDER
    assert role["configuration"]["plugins"]["enabled"] == ["zulip"]
    assert (tmp_path / "hermes.env").stat().st_mode & 0o077 == 0


def test_preflight_checks_the_proxy_and_requires_a_token(tmp_path, monkeypatch):
    proxy = Mock()
    monkeypatch.setattr(lifecycle, "check_host_proxy", proxy)
    with pytest.raises(RuntimeError, match="setup-token"):
        lifecycle.preflight_models({"model": CLAUDE})
    token = tmp_path / "token"
    token.write_text("sk-ant-oat01-fixture_token-value\n")
    token.chmod(0o600)
    keys = lifecycle.preflight_models({"model": CLAUDE | {"api_key_file": str(token)}})
    proxy.assert_called_once_with(19440, None)
    assert keys == {"default": "sk-ant-oat01-fixture_token-value"}


def serve_once(answer: bytes) -> tuple[int, list[bytes]]:
    server = socket.create_server(("127.0.0.1", 0))
    received: list[bytes] = []

    def accept():
        with server, server.accept()[0] as client:
            received.append(client.recv(1024))
            client.sendall(answer)

    threading.Thread(target=accept, daemon=True).start()
    return server.getsockname()[1], received


def test_host_proxy_check_needs_a_tunnel_to_anthropic():
    port, received = serve_once(b"HTTP/1.1 200 Connection established\r\n\r\n")
    health.check_host_proxy(port)
    assert received[0].startswith(b"CONNECT api.anthropic.com:443 HTTP/1.1\r\n")
    port, _ = serve_once(b"HTTP/1.1 403 Filtered\r\n\r\n")
    with pytest.raises(RuntimeError, match=re.escape("403 Filtered")):
        health.check_host_proxy(port)


def test_hermes_route_check_uses_the_proxy_probe(monkeypatch):
    calls = []
    monkeypatch.setattr(health, "container", lambda *args: "hermes-lead")

    def docker(*args, **_kwargs):
        calls.append(args)
        return "HTTP/1.1 200 OK"

    monkeypatch.setattr(health, "docker", docker)
    health.check_hermes_route("campo-agent", CLAUDE, "never-sent")
    assert calls[0][-3:] == ("192.168.5.2", "19440", "api.anthropic.com")
    assert "never-sent" not in json.dumps(calls)


def test_image_pins_match_the_catalog():
    import yaml

    pins = dict(
        line.split("=", 1)
        for line in (ROOT / "recipes/runtime-images/pins.env").read_text().splitlines()
        if line and not line.startswith("#")
    )
    hermes = yaml.safe_load((ROOT / "catalog/components.yml").read_text())[
        "stack_catalog"
    ]["hermes"]
    assert hermes["claude_code"]["version"] == pins["CLAUDE_CODE_VERSION"]
    assert hermes["claude_code"]["url"] == pins["CLAUDE_CODE_URL"]
    assert hermes["claude_code"]["sha256"] == pins["CLAUDE_CODE_SHA256"]
    assert pins["CLAUDE_CODE_VERSION"] in pins["CLAUDE_CODE_URL"]
    plugin = hermes["claude_plugin"]
    assert plugin["revision"] == pins["CLAUDE_PLUGIN_REVISION"]
    assert plugin["archive"] == pins["CLAUDE_PLUGIN_ARCHIVE"]
    assert plugin["sha256"] == pins["CLAUDE_PLUGIN_SHA256"]
    assert plugin["revision"] in plugin["archive"]
