"""Copies of the Hermes rules that decide whether a route update clears a fallback.

Unit tests apply these copies. test_sandbox_hermes_fallback_native runs the same
cases through the real functions in the pinned Hermes image, so a Hermes change
that breaks the copies fails there.
"""

from typing import Any

from control_plane.sandbox import managed_models, models


def merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    """Copy of hermes_cli.config._deep_merge, which PUT /api/config applies."""
    result = dict(base)
    for key, value in override.items():
        if isinstance(result.get(key), dict) and isinstance(value, dict):
            result[key] = merge(result[key], value)
        elif not (isinstance(result.get(key), dict) and value is None):
            result[key] = value
    return result


def fallback_chain(config: dict[str, Any]) -> list[dict[str, Any]]:
    """Copy of hermes_cli.fallback_config.get_fallback_chain for fallback_model."""
    raw = config.get("fallback_model")
    entries = [raw] if isinstance(raw, dict) else raw if isinstance(raw, list) else []
    return [
        entry
        for entry in entries
        if isinstance(entry, dict) and entry.get("provider") and entry.get("model")
    ]


def cases(model: dict[str, Any]) -> dict[str, tuple[dict[str, Any], dict[str, Any]]]:
    """Saved config with a fallback, and the update that moves it to *model*."""
    saved = models.render(
        {},
        model | {"fallback": "claude-sonnet-5-5"},
        models.OAUTH_TOKEN_ENV,
        guest=True,
    )
    update = managed_models.route_update(model, models.OAUTH_TOKEN_ENV)
    omitted = {key: value for key, value in update.items() if key != "fallback_model"}
    # A gateway fallback carries base_url and key_env that a Claude fallback must drop.
    gateway = models.render(
        {},
        {"name": "local", "port": 18818, "transport": "chat_completions"}
        | {"fallback": GATEWAY},
        models.ASSIGNED_KEY_ENV,
        guest=True,
    )
    replaced = managed_models.route_update(
        model | {"fallback": "claude-sonnet-5-5"}, models.OAUTH_TOKEN_ENV
    )
    return {
        "cleared": (saved, update),
        "omitted": (saved, omitted),
        "replaced": (gateway, replaced),
    }


GATEWAY = {"name": "deepseek", "port": 19439, "transport": "chat_completions"}
