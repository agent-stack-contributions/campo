"""A model without a key can fall back to a keyed route of its own, such as a gateway."""

import pytest

from control_plane.sandbox import health, lifecycle, managed_models, models, settings
from tests import hermes_fallback_rules as rules

REVISION = "a" * 40


def plan(tmp_path, **override):
    key = tmp_path / "gateway.key"
    key.write_text("fixture-gateway-key\n")
    key.chmod(0o600)
    catalog = {
        "local": {"name": "local-model", "port": 18818, "fallback": "gateway"},
        "gateway": {
            "name": "deepseek",
            "port": 19439,
            "api_key_file": "gateway.key",
            "reasoning_effort": "medium",
            "context_window": 65536,
        },
    } | override
    conf = {
        "models": catalog,
        "default_model": "gateway",
        "agent_models": {"lead": "local"},
    }
    return models.model_plan(conf, tmp_path)


def test_fallback_is_the_routes_own_endpoint_and_key(tmp_path):
    lead = plan(tmp_path)["agent_models"]["lead"]
    assert lead["fallback"] == {
        "name": "deepseek",
        "transport": "chat_completions",
        "port": 19439,
        "api_key_file": str(tmp_path / "gateway.key"),
    }
    native = models.render({}, lead, models.ASSIGNED_KEY_ENV, guest=True)
    # The local primary never receives the gateway's key.
    assert native["model"] == {
        "default": "local-model",
        "provider": "custom",
        "base_url": "http://192.168.5.2:18818/v1",
    }
    assert native["fallback_model"] == {
        "provider": "custom",
        "model": "deepseek",
        "base_url": "http://192.168.5.2:19439/v1",
        "key_env": models.ASSIGNED_KEY_ENV,
    }
    assert "api_key_file" not in models.public(lead)["fallback"]


def test_saved_state_keeps_the_fallback_route(tmp_path):
    result = plan(tmp_path)
    saved = {"revision": REVISION, **result}
    assert settings.applied(saved)["agent_models"] == result["agent_models"]
    lead = result["agent_models"]["lead"]
    keyed = lead | {"api_key_file": lead["fallback"]["api_key_file"]}
    with pytest.raises(ValueError, match="primary without api_key_file"):
        models.saved_route(keyed, tmp_path)


def test_a_responses_fallback_keeps_its_api_mode(tmp_path):
    gateway = {"name": "gpt", "port": 19439, "transport": "responses"}
    lead = plan(tmp_path, gateway=gateway)["agent_models"]["lead"]
    native = models.render({}, lead, None, guest=False)
    assert native["fallback_model"] == {
        "provider": "custom",
        "model": "gpt",
        "base_url": "http://127.0.0.1:19439/v1",
        "api_mode": "codex_responses",
    }


@pytest.mark.parametrize(
    ("override", "message"),
    [
        (
            {
                "local": {
                    "name": "local-model",
                    "port": 18818,
                    "api_key_file": "gateway.key",
                    "fallback": "gateway",
                }
            },
            "has an api_key_file",
        ),
        (
            {
                "gateway": {
                    "name": "claude-sonnet-5-5",
                    "port": 19440,
                    "transport": "claude_subscription",
                    "api_key_file": "gateway.key",
                }
            },
            "must be a claude_subscription model",
        ),
    ],
)
def test_fallback_route_rules(tmp_path, override, message):
    with pytest.raises(ValueError, match=message):
        plan(tmp_path, **override)


def test_preflight_checks_each_route_with_its_own_key(tmp_path, monkeypatch):
    result = plan(tmp_path)
    checks = []
    monkeypatch.setattr(
        lifecycle, "check_host_model", lambda *args: checks.append(args)
    )
    keys = lifecycle.preflight_models(result)
    assert checks == [
        ("deepseek", 19439, "fixture-gateway-key"),
        ("local-model", 18818, None),
    ]
    # Every catalog alias is staged as a route of its own, so the alias names
    # resolve to the same endpoint and key as the roles that already use them.
    assert keys == {
        "default": "fixture-gateway-key",
        "lead": "fixture-gateway-key",
        "gateway": "fixture-gateway-key",
        "local": "fixture-gateway-key",
    }


def test_guest_check_sends_the_key_to_the_fallback_only(tmp_path, monkeypatch):
    lead = models.public(plan(tmp_path)["agent_models"]["lead"])
    probes = []
    monkeypatch.setattr(health, "check_hermes_model", lambda *args: probes.append(args))
    health.check_hermes_route("campo-agent", lead, "fixture-gateway-key")
    assert probes == [
        ("campo-agent", "deepseek", 19439, "fixture-gateway-key"),
        ("campo-agent", "local-model", 18818, None),
    ]


def down(name):
    def check(model_name, *args):
        if model_name == name:
            raise RuntimeError(f"Start your OpenAI-compatible model server for {name}.")

    return check


def test_apply_continues_with_a_warning_while_the_primary_is_down(
    tmp_path, monkeypatch, capsys
):
    result = plan(tmp_path)
    monkeypatch.setattr(lifecycle, "check_host_model", down("local-model"))
    keys = lifecycle.preflight_models(result)
    assert keys["lead"] == "fixture-gateway-key"
    warning = capsys.readouterr().err
    assert "local-model is not answering" in warning
    assert "Agents use deepseek until it does." in warning


def test_apply_stops_while_the_fallback_is_down(tmp_path, monkeypatch):
    result = plan(tmp_path)
    monkeypatch.setattr(lifecycle, "check_host_model", down("deepseek"))
    with pytest.raises(RuntimeError, match="deepseek"):
        lifecycle.preflight_models(result)


def test_a_model_without_fallback_still_must_answer(tmp_path, monkeypatch):
    result = plan(tmp_path)
    result["agent_models"]["lead"].pop("fallback")
    monkeypatch.setattr(lifecycle, "check_host_model", down("local-model"))
    with pytest.raises(RuntimeError, match="local-model"):
        lifecycle.preflight_models(result)


def test_guest_check_warns_while_the_primary_is_down(tmp_path, monkeypatch, capsys):
    lead = models.public(plan(tmp_path)["agent_models"]["lead"])
    monkeypatch.setattr(
        health,
        "check_hermes_model",
        lambda profile, name, *args: down("local-model")(name),
    )
    health.check_hermes_route("campo-agent", lead, "fixture-gateway-key")
    assert "local-model is not answering" in capsys.readouterr().err
    monkeypatch.setattr(
        health,
        "check_hermes_model",
        lambda profile, name, *args: down("deepseek")(name),
    )
    with pytest.raises(RuntimeError, match="deepseek"):
        health.check_hermes_route("campo-agent", lead, "fixture-gateway-key")


def test_route_update_replaces_a_gateway_fallback_whole(tmp_path):
    lead = plan(tmp_path)["agent_models"]["lead"]
    update = managed_models.route_update(lead, models.ASSIGNED_KEY_ENV)
    assert update["model"]["key_env"] is None
    assert update["fallback_model"] == [
        {
            "provider": "custom",
            "model": "deepseek",
            "base_url": "http://192.168.5.2:19439/v1",
            "key_env": models.ASSIGNED_KEY_ENV,
        }
    ]
    saved, replaced = rules.cases(
        {"name": "claude-opus-5-5", "port": 19440, "transport": models.CLAUDE}
    )["replaced"]
    assert rules.fallback_chain(rules.merge(saved, replaced)) == [
        {"provider": models.CLAUDE_PROVIDER, "model": "claude-sonnet-5-5"}
    ]
