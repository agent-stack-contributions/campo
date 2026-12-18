"""Validate and resolve connected-host Zulip configuration for Hermes profiles."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from control_plane.chat.zulip import (
    ZULIP_CHATMODES,
    ZULIP_DM_POLICIES,
    ZulipProfileEnv,
    render_zulip_env,
)

ZULIP_INGRESS_MODES = ("paperclip", "hermes")

HOST_ZULIP_KEYS = frozenset(
    {
        "enabled",
        "ingress",
        "url",
        "streams",
        "allowed_users",
        "dm_policy",
        "chatmode",
        "home_channel",
        "allow_agent_mentions",
    }
)
PROFILE_ZULIP_KEYS = frozenset(
    {
        "enabled",
        "email",
        "env_file",
        "streams",
        "allowed_users",
        "dm_policy",
        "chatmode",
        "home_channel",
    }
)


@dataclass(frozen=True)
class ZulipConfig:  # pylint: disable=too-many-instance-attributes
    """Host-level Zulip connection and default channel policy."""

    enabled: bool = False
    # Default to `paperclip` so Paperclip owns Zulip event queues and runs every
    # Zulip turn inside a persisted heartbeat run (`X-Paperclip-Run-Id`), keeping
    # issue writes audited and safe; set `hermes` for legacy direct plugin polling.
    ingress: str = "paperclip"
    url: str = ""
    streams: tuple[str, ...] = ()
    allowed_users: tuple[str, ...] = ()
    dm_policy: str = "allowlist"
    chatmode: str = "oncall"
    home_channel: str | None = None
    # When omitted under `ingress: hermes`, every Zulip-enabled profile accepts
    # @mentions from sibling profiles in shared streams (`ZULIP_GROUP_ALLOW_FROM`)
    # while keeping DMs restricted to human `allowed_users` (`ZULIP_ALLOWED_USERS`).
    # Explicitly setting this field under `ingress: paperclip` is rejected.
    allow_agent_mentions: bool | None = None


@dataclass(frozen=True)
class ProfileZulipConfig:  # pylint: disable=too-many-instance-attributes
    """Per-profile Zulip bot identity and optional overrides."""

    email: str
    enabled: bool = True
    env_file: Path | None = None
    streams: tuple[str, ...] | None = None
    allowed_users: tuple[str, ...] | None = None
    dm_policy: str | None = None
    chatmode: str | None = None
    home_channel: str | None = None


def _mapping(value: Any, allowed: frozenset[str], label: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError(f"{label} must be a mapping")
    extra = sorted(set(value) - allowed)
    if extra:
        raise ValueError(f"{label} has unknown keys: {', '.join(extra)}")
    return value


def _single_line(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} must be a non-empty string")
    cleaned = value.strip()
    if any(ch in cleaned for ch in ("\n", "\r")):
        raise ValueError(f"{label} must be a single line")
    return cleaned


def _email(value: Any, label: str) -> str:
    cleaned = _single_line(value, label)
    if "@" not in cleaned or any(ch.isspace() for ch in cleaned) or "," in cleaned:
        raise ValueError(f"{label} must be a valid email address")
    return cleaned


def _email_list(raw: Any, label: str) -> tuple[str, ...]:
    if not isinstance(raw, list):
        raise ValueError(f"{label} must be a list of email addresses")
    return tuple(_email(item, f"{label}[{idx}]") for idx, item in enumerate(raw))


def _stream_list(raw: Any, label: str) -> tuple[str, ...]:
    if not isinstance(raw, list):
        raise ValueError(f"{label} must be a list of channel names")
    seen: set[str] = set()
    items: list[str] = []
    for idx, entry in enumerate(raw):
        cleaned = _single_line(entry, f"{label}[{idx}]")
        if "," in cleaned:
            raise ValueError(f"{label}[{idx}] cannot contain commas")
        if cleaned not in seen:
            seen.add(cleaned)
            items.append(cleaned)
    return tuple(items)


def _choice(value: Any, choices: tuple[str, ...], label: str) -> str:
    cleaned = _single_line(value, label)
    if cleaned not in choices:
        raise ValueError(f"{label} must be one of {', '.join(choices)}")
    return cleaned


def _home_channel(value: Any, label: str) -> str | None:
    if value is None:
        return None
    if isinstance(value, int) and not isinstance(value, bool):
        return str(value)
    return _single_line(value, label)


def _bool_field(value: Any, label: str) -> bool:
    if type(value) is not bool:
        raise ValueError(f"{label} must be true or false")
    return value


def parse_zulip_config(raw: Any) -> ZulipConfig:
    """Parse and validate top-level `zulip:` host settings."""
    if raw is None:
        return ZulipConfig()
    data = _mapping(raw, HOST_ZULIP_KEYS, "zulip")
    enabled = _bool_field(data.get("enabled", False), "zulip.enabled")
    if not enabled:
        return ZulipConfig(enabled=False)
    ingress = _choice(
        data.get("ingress", "paperclip"), ZULIP_INGRESS_MODES, "zulip.ingress"
    )
    url = _single_line(data.get("url"), "zulip.url").rstrip("/")
    if not url.startswith(("http://", "https://")):
        raise ValueError("zulip.url must start with http:// or https://")
    return ZulipConfig(
        enabled=True,
        ingress=ingress,
        url=url,
        streams=_stream_list(data.get("streams", []), "zulip.streams"),
        allowed_users=_email_list(data.get("allowed_users", []), "zulip.allowed_users"),
        dm_policy=_choice(
            data.get("dm_policy", "allowlist"), ZULIP_DM_POLICIES, "zulip.dm_policy"
        ),
        chatmode=_choice(
            data.get("chatmode", "oncall"), ZULIP_CHATMODES, "zulip.chatmode"
        ),
        home_channel=_home_channel(data.get("home_channel"), "zulip.home_channel"),
        allow_agent_mentions=(
            _bool_field(data["allow_agent_mentions"], "zulip.allow_agent_mentions")
            if "allow_agent_mentions" in data
            else None
        ),
    )


def parse_profile_zulip(
    raw: Any, label: str, base_dir: Path | None = None
) -> ProfileZulipConfig | None:
    """Parse optional `hermes.profiles[].zulip` bot settings without secrets."""
    if raw is None:
        return None
    if isinstance(raw, dict) and "api_key" in raw:
        raise ValueError(
            f"{label}.api_key is not allowed in YAML; place ZULIP_API_KEY in env_file"
        )
    data = _mapping(raw, PROFILE_ZULIP_KEYS, label)
    enabled = _bool_field(data.get("enabled", True), f"{label}.enabled")
    if not enabled:
        return ProfileZulipConfig(email="", enabled=False)
    env_file: Path | None = None
    if "env_file" in data:
        raw_env = Path(_single_line(data["env_file"], f"{label}.env_file")).expanduser()
        if not raw_env.is_absolute() and base_dir is not None:
            env_file = (base_dir / raw_env).resolve()
        else:
            env_file = raw_env.resolve()
    return ProfileZulipConfig(
        email=_email(data.get("email"), f"{label}.email"),
        enabled=True,
        env_file=env_file,
        streams=(
            _stream_list(data["streams"], f"{label}.streams")
            if "streams" in data
            else None
        ),
        allowed_users=(
            _email_list(data["allowed_users"], f"{label}.allowed_users")
            if "allowed_users" in data
            else None
        ),
        dm_policy=(
            _choice(data["dm_policy"], ZULIP_DM_POLICIES, f"{label}.dm_policy")
            if "dm_policy" in data
            else None
        ),
        chatmode=(
            _choice(data["chatmode"], ZULIP_CHATMODES, f"{label}.chatmode")
            if "chatmode" in data
            else None
        ),
        home_channel=(
            _home_channel(data["home_channel"], f"{label}.home_channel")
            if "home_channel" in data
            else None
        ),
    )


def _validate_paperclip_host_fields(zulip: ZulipConfig) -> None:
    if zulip.streams:
        raise ValueError(
            "zulip.streams is only supported with zulip.ingress: 'hermes'; "
            "under 'paperclip', manage stream subscriptions and enabled channels "
            "in Zulip and Paperclip"
        )
    if zulip.allowed_users:
        raise ValueError(
            "zulip.allowed_users is only supported with zulip.ingress: 'hermes'; "
            "under 'paperclip', link allowed human operators to Paperclip accounts "
            "in the Paperclip UI"
        )
    if zulip.allow_agent_mentions is not None:
        raise ValueError(
            "zulip.allow_agent_mentions is only supported with zulip.ingress: 'hermes'; "
            "Paperclip ignores bot-authored Zulip messages by default"
        )
    if zulip.home_channel is not None:
        raise ValueError(
            "zulip.home_channel is only supported with zulip.ingress: 'hermes'"
        )


def _validate_paperclip_profile_fields(
    profile: Any,
    pz: ProfileZulipConfig,
    default_company: str | None,
    runtime_env_files: set[Path],
) -> None:
    for field_name in ("streams", "allowed_users", "home_channel"):
        if getattr(pz, field_name) is not None:
            raise ValueError(
                f"hermes profile {profile.id!r} zulip.{field_name} is only supported "
                "with zulip.ingress: 'hermes'"
            )
    if pz.env_file is not None and pz.env_file.resolve() in runtime_env_files:
        raise ValueError(
            f"hermes profile {profile.id!r} zulip.env_file must be a separate "
            "host-only file from Hermes runtime env_file under zulip.ingress: 'paperclip'"
        )
    pp = getattr(profile, "paperclip", None)
    if pp is None or not getattr(pp, "agent_id", None):
        raise ValueError(
            f"hermes profile {profile.id!r} requires paperclip.agent_id "
            "when zulip.ingress is 'paperclip'"
        )
    if not (getattr(pp, "company_id", None) or default_company):
        raise ValueError(
            f"hermes profile {profile.id!r} requires paperclip.company_id "
            "(or top-level paperclip.company_id) when zulip.ingress is 'paperclip'"
        )


def validate_host_zulip(
    zulip: ZulipConfig,
    profiles: Sequence[Any],
    paperclip: Any = None,
) -> None:
    """Check cross-profile Zulip invariants (host enablement, unique emails, bindings)."""
    seen_emails: set[str] = set()
    default_company = getattr(paperclip, "company_id", None) if paperclip else None
    runtime_env_files = {
        p.env_file.resolve()
        for p in profiles
        if getattr(p, "env_file", None) is not None
    }
    if zulip.enabled and zulip.ingress == "paperclip":
        _validate_paperclip_host_fields(zulip)
    for profile in profiles:
        pz = profile.zulip
        if pz is None or not pz.enabled:
            continue
        if not zulip.enabled:
            raise ValueError(
                f"hermes profile {profile.id!r} enables zulip while top-level zulip.enabled is false"
            )
        lowered = pz.email.lower()
        if lowered in seen_emails:
            raise ValueError(f"duplicate hermes profile zulip email: {pz.email}")
        seen_emails.add(lowered)
        if zulip.ingress == "paperclip":
            _validate_paperclip_profile_fields(
                profile, pz, default_company, runtime_env_files
            )
        elif pz.env_file is not None:
            raise ValueError(
                f"hermes profile {profile.id!r} zulip.env_file is only supported "
                "with zulip.ingress: 'paperclip'; under 'hermes', place ZULIP_API_KEY "
                "in profile.env_file"
            )


def profile_zulip_env(
    zulip: ZulipConfig,
    profile: Any,
    all_profiles: Sequence[Any],
) -> dict[str, str]:
    """Resolve `ZULIP_*` runtime variables for one enabled host profile."""
    pz: ProfileZulipConfig | None = profile.zulip
    if not zulip.enabled or pz is None or not pz.enabled:
        return {}
    allowed_users = (
        pz.allowed_users if pz.allowed_users is not None else zulip.allowed_users
    )
    group_allow: list[str] = list(allowed_users)
    seen = {email.lower() for email in group_allow}
    if zulip.allow_agent_mentions is not False:
        for peer in all_profiles:
            peer_zulip = peer.zulip
            if (
                peer.id != profile.id
                and peer_zulip is not None
                and peer_zulip.enabled
                and peer_zulip.email.lower() not in seen
            ):
                seen.add(peer_zulip.email.lower())
                group_allow.append(peer_zulip.email)
    return render_zulip_env(
        ZulipProfileEnv(
            site=zulip.url,
            email=pz.email,
            streams=pz.streams if pz.streams is not None else zulip.streams,
            allowed_users=allowed_users,
            group_allow_from=tuple(group_allow),
            chatmode=pz.chatmode if pz.chatmode is not None else zulip.chatmode,
            dm_policy=pz.dm_policy if pz.dm_policy is not None else zulip.dm_policy,
            home_channel=(
                pz.home_channel if pz.home_channel is not None else zulip.home_channel
            ),
        )
    )
