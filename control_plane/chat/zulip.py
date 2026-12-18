"""Shared Zulip platform and display configuration helpers for Hermes profiles."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

# Default to `oncall` in shared streams (requires an explicit `@mention` so two bots in
# the same topic do not reply in a loop) and `allowlist` for DMs (restricts direct chat
# to listed human operators). `history_mode=always` and `topic_sessions=true` isolate
# Hermes session state per Zulip topic while supplying full thread context.
ZULIP_CHATMODES = ("oncall", "onmessage")
ZULIP_DM_POLICIES = ("allowlist", "disabled")
ZULIP_HISTORY_MODES = ("always", "mention", "never")

# Suppress Hermes tool-progress bubbles, intermediate narration turns, warning/busy
# notices, and restart banners in Zulip so channels stay focused on decisions.
# These keys are tied to the pinned Hermes runtime (gateway/display_config.py
# OVERRIDEABLE_KEYS and gateway/config.py PlatformConfig); Hermes silently ignores
# unknown display keys or falls back to noisy defaults if a key is renamed. Before
# upgrading the pinned Hermes image, verify these keys against OVERRIDEABLE_KEYS
# and PlatformConfig.from_dict in the new image and check a live Zulip reply for
# suppressed progress, narration, and restart notices.
QUIET_ZULIP_DISPLAY: dict[str, Any] = {
    "tool_progress": "off",
    "streaming": False,
    "interim_assistant_messages": False,
    "suppress_warning_notifications": True,
    "long_running_notifications": False,
    "busy_ack_detail": False,
    "busy_steer_ack_enabled": False,
}

ZULIP_PROFILE_CONFIG: dict[str, Any] = {
    "plugins": {"enabled": ["zulip"]},
    "gateway": {
        "platforms": {
            "zulip": {
                "enabled": True,
                "gateway_restart_notification": False,
            }
        }
    },
    "display": {"platforms": {"zulip": QUIET_ZULIP_DISPLAY}},
}


def apply_zulip_config(configuration: dict[str, Any]) -> None:
    """Merge the quiet Zulip platform and display defaults into a Hermes profile."""
    plugins = configuration.setdefault("plugins", {})
    enabled = list(plugins.get("enabled", []))
    if "zulip" not in enabled:
        enabled.append("zulip")
    plugins["enabled"] = enabled
    zulip_gateway = (
        configuration.setdefault("gateway", {})
        .setdefault("platforms", {})
        .setdefault("zulip", {})
    )
    zulip_gateway.update(ZULIP_PROFILE_CONFIG["gateway"]["platforms"]["zulip"])
    zulip_display = (
        configuration.setdefault("display", {})
        .setdefault("platforms", {})
        .setdefault("zulip", {})
    )
    zulip_display.update(QUIET_ZULIP_DISPLAY)


@dataclass(frozen=True)
class ZulipProfileEnv:  # pylint: disable=too-many-instance-attributes
    """Non-secret Zulip runtime environment settings for one Hermes profile."""

    site: str
    email: str
    streams: tuple[str, ...] = ()
    allowed_users: tuple[str, ...] = ()
    group_allow_from: tuple[str, ...] = ()
    chatmode: str = "oncall"
    dm_policy: str = "allowlist"
    home_channel: str | None = None
    history_mode: str = "always"
    topic_sessions: bool = True


def render_zulip_env(settings: ZulipProfileEnv) -> dict[str, str]:
    """Build deterministic non-secret `ZULIP_*` environment entries for Hermes.

    Never emits `ZULIP_API_KEY`; operators place bot credentials in a separate
    `0600` `env_file`.
    """
    env: dict[str, str] = {
        "ZULIP_SITE": settings.site,
        "ZULIP_EMAIL": settings.email,
        "ZULIP_CHATMODE": settings.chatmode,
        "ZULIP_REQUIRE_MENTION": "true" if settings.chatmode == "oncall" else "false",
        "ZULIP_HISTORY_MODE": settings.history_mode,
        "ZULIP_TOPIC_SESSIONS": "true" if settings.topic_sessions else "false",
        "ZULIP_DM_POLICY": settings.dm_policy,
    }
    if settings.streams:
        env["ZULIP_STREAMS"] = ",".join(settings.streams)
    if settings.allowed_users:
        env["ZULIP_ALLOWED_USERS"] = ",".join(settings.allowed_users)
    if settings.group_allow_from:
        env["ZULIP_GROUP_POLICY"] = "allowlist"
        env["ZULIP_GROUP_ALLOW_FROM"] = ",".join(settings.group_allow_from)
    else:
        env["ZULIP_GROUP_POLICY"] = "open"
    if settings.home_channel is not None:
        # Setting the Zulip home channel stops Hermes from posting the repeated
        # "No home channel is set for Zulip" notice on new sessions.
        env["ZULIP_HOME_CHANNEL"] = settings.home_channel
    return env
