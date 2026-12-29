"""Validate, render, and diagnose moderated Zulip roundtable settings on hosts."""

from __future__ import annotations

import shlex
import shutil
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from control_plane.common.yaml_io import atomic_write_json
from control_plane.discussions.clients import extract_host_header
from control_plane.discussions.moderator import HERMES_LEAN_PREFIX
from control_plane.discussions.protocol import (
    DEFAULT_HARD_MAX_TURNS,
    DEFAULT_MAX_TURNS,
    DEFAULT_MIN_ROUNDS,
    DEFAULT_MODE,
    DEFAULT_ROUND_ONE_TIMEOUT_SECONDS,
    DEFAULT_TURN_TIMEOUT_SECONDS,
    DISCUSSION_MODES,
    MAX_HARD_MAX_TURNS,
    MIN_HARD_MAX_TURNS,
)
from control_plane.host.zulip_urls import parse_http_url
from control_plane.systemd import ServiceSpec, render_service

if TYPE_CHECKING:
    from control_plane.host.config import HermesProfile, HostConfig, ModelBinding
    from control_plane.host.zulip import ZulipConfig

# Polling every 10 seconds catches new `[roundtable ...]` posts and human
# `pause`/`stop`/`wrap up` overrides promptly without putting load on Zulip.
DEFAULT_POLL_INTERVAL_SECONDS = 10
MIN_POLL_INTERVAL_SECONDS = 2
MAX_POLL_INTERVAL_SECONDS = 300
MIN_TIMEOUT_SECONDS = 15
MAX_TIMEOUT_SECONDS = 1800
MIN_ROUNDTABLE_PARTICIPANTS = 2
PROBE_TIMEOUT_SECONDS = 3.0
MODERATOR_PLUGIN_DIR = Path(__file__).parents[1] / "hermes_plugins" / "campo_moderator"

DISCUSSIONS_KEYS = frozenset(
    {
        "enabled",
        "moderator_model",
        "moderator_profile",
        "moderator_url",
        "moderator_env_file",
        "moderator_poster_profile",
        "zulip_api_url",
        "streams",
        "allowed_users",
        "paperclip_env_file",
        "default_mode",
        "default_min_rounds",
        "default_max_turns",
        "hard_max_turns",
        "round_one_timeout_seconds",
        "turn_timeout_seconds",
        "poll_interval_seconds",
    }
)


@dataclass(frozen=True)
class DiscussionsConfig:  # pylint: disable=too-many-instance-attributes
    """Optional `zulip.discussions:` settings for moderated roundtables."""

    enabled: bool = False
    moderator_model: str | None = None
    moderator_profile: str | None = None
    moderator_url: str | None = None
    moderator_env_file: Path | None = None
    moderator_poster_profile: str | None = None
    zulip_api_url: str | None = None
    streams: tuple[str, ...] = ()
    allowed_users: tuple[str, ...] = ()
    paperclip_env_file: Path | None = None
    default_mode: str = DEFAULT_MODE
    default_min_rounds: int = DEFAULT_MIN_ROUNDS
    default_max_turns: int = DEFAULT_MAX_TURNS
    hard_max_turns: int = DEFAULT_HARD_MAX_TURNS
    round_one_timeout_seconds: int = DEFAULT_ROUND_ONE_TIMEOUT_SECONDS
    turn_timeout_seconds: int = DEFAULT_TURN_TIMEOUT_SECONDS
    poll_interval_seconds: int = DEFAULT_POLL_INTERVAL_SECONDS


def _mapping(value: Any, label: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError(f"{label} must be a mapping")
    extra = sorted(set(value) - DISCUSSIONS_KEYS)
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


def _opt_str(data: dict[str, Any], key: str) -> str | None:
    return (
        None
        if data.get(key) is None
        else _single_line(data[key], f"zulip.discussions.{key}")
    )


def _opt_url(data: dict[str, Any], key: str) -> str | None:
    raw = _opt_str(data, key)
    if raw is None:
        return None
    return parse_http_url(raw, f"zulip.discussions.{key}")


def _opt_path(data: dict[str, Any], key: str, base_dir: Path | None) -> Path | None:
    raw = _opt_str(data, key)
    if raw is None:
        return None
    resolved = Path(raw).expanduser()
    if not resolved.is_absolute() and base_dir is not None:
        return (base_dir / resolved).resolve()
    return resolved.resolve()


def _int_range(value: Any, min_val: int, max_val: int, label: str) -> int:
    if type(value) is not int or not min_val <= value <= max_val:
        raise ValueError(f"{label} must be an integer between {min_val} and {max_val}")
    return value


def _streams(raw: Any) -> tuple[str, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise ValueError("zulip.discussions.streams must be a list of channel names")
    seen: set[str] = set()
    items: list[str] = []
    for idx, entry in enumerate(raw):
        cleaned = _single_line(entry, f"zulip.discussions.streams[{idx}]")
        if cleaned not in seen:
            seen.add(cleaned)
            items.append(cleaned)
    return tuple(items)


def _email_list(raw: Any) -> tuple[str, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise ValueError("zulip.discussions.allowed_users must be a list of emails")
    cleaned: list[str] = []
    for idx, entry in enumerate(raw):
        addr = _single_line(entry, f"zulip.discussions.allowed_users[{idx}]").lower()
        if "@" not in addr or any(ch.isspace() for ch in addr) or "," in addr:
            raise ValueError(
                f"zulip.discussions.allowed_users[{idx}] must be a valid email address"
            )
        if addr not in cleaned:
            cleaned.append(addr)
    return tuple(cleaned)


def parse_discussions_config(
    raw: Any, base_dir: Path | None = None
) -> DiscussionsConfig:
    """Parse and validate optional `zulip.discussions:` settings."""
    if raw is None:
        return DiscussionsConfig()
    data = _mapping(raw, "zulip.discussions")
    enabled = data.get("enabled", False)
    if type(enabled) is not bool:
        raise ValueError("zulip.discussions.enabled must be true or false")
    if not enabled:
        # Keep zulip_api_url: `campo host doctor` uses it as a direct probe
        # origin even when discussions are disabled (see docs/host-deployment.md).
        # Validate it the same way as the enabled path; other discussion-only
        # settings remain ignored.
        return DiscussionsConfig(
            enabled=False, zulip_api_url=_opt_url(data, "zulip_api_url")
        )
    default_mode = _single_line(
        data.get("default_mode", DEFAULT_MODE), "zulip.discussions.default_mode"
    )
    if default_mode not in DISCUSSION_MODES:
        raise ValueError(
            "zulip.discussions.default_mode must be one of "
            f"{', '.join(DISCUSSION_MODES)}"
        )
    hard_max = _int_range(
        data.get("hard_max_turns", DEFAULT_HARD_MAX_TURNS),
        MIN_HARD_MAX_TURNS,
        MAX_HARD_MAX_TURNS,
        "zulip.discussions.hard_max_turns",
    )
    default_max = _int_range(
        data.get("default_max_turns", min(DEFAULT_MAX_TURNS, hard_max)),
        MIN_HARD_MAX_TURNS,
        hard_max,
        "zulip.discussions.default_max_turns",
    )
    default_min = _int_range(
        data.get("default_min_rounds", DEFAULT_MIN_ROUNDS),
        1,
        max(1, default_max - 1),
        "zulip.discussions.default_min_rounds",
    )
    return DiscussionsConfig(
        enabled=True,
        moderator_model=_opt_str(data, "moderator_model"),
        moderator_profile=_opt_str(data, "moderator_profile"),
        moderator_url=_opt_url(data, "moderator_url"),
        moderator_env_file=_opt_path(data, "moderator_env_file", base_dir),
        moderator_poster_profile=_opt_str(data, "moderator_poster_profile"),
        zulip_api_url=_opt_url(data, "zulip_api_url"),
        streams=_streams(data.get("streams")),
        allowed_users=_email_list(data.get("allowed_users")),
        paperclip_env_file=_opt_path(data, "paperclip_env_file", base_dir),
        default_mode=default_mode,
        default_min_rounds=default_min,
        default_max_turns=default_max,
        hard_max_turns=hard_max,
        round_one_timeout_seconds=_int_range(
            data.get("round_one_timeout_seconds", DEFAULT_ROUND_ONE_TIMEOUT_SECONDS),
            MIN_TIMEOUT_SECONDS,
            MAX_TIMEOUT_SECONDS,
            "zulip.discussions.round_one_timeout_seconds",
        ),
        turn_timeout_seconds=_int_range(
            data.get("turn_timeout_seconds", DEFAULT_TURN_TIMEOUT_SECONDS),
            MIN_TIMEOUT_SECONDS,
            MAX_TIMEOUT_SECONDS,
            "zulip.discussions.turn_timeout_seconds",
        ),
        poll_interval_seconds=_int_range(
            data.get("poll_interval_seconds", DEFAULT_POLL_INTERVAL_SECONDS),
            MIN_POLL_INTERVAL_SECONDS,
            MAX_POLL_INTERVAL_SECONDS,
            "zulip.discussions.poll_interval_seconds",
        ),
    )


def _find_moderator_profile(
    disc: DiscussionsConfig, profiles: Sequence[HermesProfile]
) -> HermesProfile:
    by_id = {p.id: p for p in profiles}
    if disc.moderator_profile is not None:
        if disc.moderator_profile not in by_id:
            raise ValueError(
                "zulip.discussions.moderator_profile must match a hermes profile id: "
                f"{disc.moderator_profile!r}"
            )
        return by_id[disc.moderator_profile]
    if disc.moderator_model is not None:
        for profile in profiles:
            if profile.model_key == disc.moderator_model:
                return profile
        raise ValueError(
            "zulip.discussions.moderator_model must be used by at least one "
            f"hermes profile: {disc.moderator_model!r}"
        )
    raise ValueError(
        "zulip.discussions requires moderator_model, moderator_profile, or moderator_url"
    )


def validate_host_discussions(
    zulip: ZulipConfig,
    profiles: Sequence[HermesProfile],
    models: Mapping[str, ModelBinding],
) -> None:
    """Validate `zulip.discussions` against host Zulip, models, and profiles."""
    disc = zulip.discussions
    if not disc.enabled:
        return
    if not zulip.enabled:
        raise ValueError("zulip.discussions.enabled requires zulip.enabled: true")
    zulip_profiles = [p for p in profiles if p.zulip is not None and p.zulip.enabled]
    if len(zulip_profiles) < MIN_ROUNDTABLE_PARTICIPANTS:
        raise ValueError(
            "zulip.discussions requires at least "
            f"{MIN_ROUNDTABLE_PARTICIPANTS} Zulip-enabled hermes profiles"
        )
    if not (disc.streams or zulip.streams):
        raise ValueError(
            "zulip.discussions.enabled requires zulip.discussions.streams "
            "(or zulip.streams under ingress: hermes) to be non-empty"
        )
    if disc.moderator_poster_profile is not None:
        if not any(p.id == disc.moderator_poster_profile for p in zulip_profiles):
            raise ValueError(
                "zulip.discussions.moderator_poster_profile must name a "
                f"Zulip-enabled profile: {disc.moderator_poster_profile!r}"
            )
    if disc.moderator_url is not None:
        if disc.moderator_model is not None and disc.moderator_model in models:
            return
        return
    if disc.moderator_model is not None and disc.moderator_model not in models:
        raise ValueError(
            "zulip.discussions.moderator_model must name a key in models: "
            f"{disc.moderator_model!r}"
        )
    _find_moderator_profile(disc, profiles)


def resolve_zulip_api_url(config: HostConfig) -> str:
    """Choose the Zulip REST origin for roundtable reads and bot posts."""
    disc = config.zulip.discussions
    if disc.zulip_api_url is not None:
        return disc.zulip_api_url
    if config.zulip.internal_url is not None:
        return config.zulip.internal_url
    return config.zulip.url


def resolve_moderator_target(config: HostConfig) -> dict[str, Any]:
    """Return non-secret connection details for the configured moderator backend."""
    disc = config.zulip.discussions
    if disc.moderator_url is not None:
        model_name = disc.moderator_model or "moderator"
        if disc.moderator_model and disc.moderator_model in config.models:
            model_name = config.models[disc.moderator_model].name
        return {
            "backend_name": "external_decision_endpoint",
            "base_url": disc.moderator_url,
            "model": model_name,
            "env_file": (
                str(disc.moderator_env_file) if disc.moderator_env_file else None
            ),
            "env_key": "MODERATOR_API_KEY",
        }
    profile = _find_moderator_profile(disc, config.hermes.profiles)
    gateway_env = config.state_dir / "hermes" / profile.id / "gateway.env"
    gateway_url = f"http://{config.hermes.listen_host}:{profile.port}"
    return {
        "backend_name": f"hermes:{profile.id}",
        "base_url": f"{gateway_url}{HERMES_LEAN_PREFIX}",
        "full_route_base_url": gateway_url,
        "model": profile.model.name,
        "env_file": str(gateway_env),
        "env_key": "API_SERVER_KEY",
    }


def install_moderator_plugin(
    config: HostConfig,
    profile: HermesProfile,
    profile_dir: Path,
    hermes_config: dict[str, Any],
) -> None:
    """Add the tool-free moderator route to the gateway that moderates, if any."""
    target = profile_dir / "plugins" / "campo-moderator"
    disc = config.zulip.discussions
    if (
        not disc.enabled
        or disc.moderator_url is not None
        or _find_moderator_profile(disc, config.hermes.profiles).id != profile.id
    ):
        if target.is_symlink() or target.is_file():
            target.unlink()
        elif target.exists():
            shutil.rmtree(target)
        return
    shutil.copytree(
        MODERATOR_PLUGIN_DIR,
        target,
        dirs_exist_ok=True,
        ignore=shutil.ignore_patterns("__pycache__"),
    )
    plugins = hermes_config.setdefault("plugins", {})
    plugins["enabled"] = [*plugins.get("enabled", []), "campo-moderator"]
    if profile.model.reasoning_effort:
        hermes_config.setdefault("auxiliary", {})["campo_moderator"] = {
            "reasoning_effort": profile.model.reasoning_effort
        }


def discussions_runtime_path(config: HostConfig) -> Path:
    return config.state_dir / "discussions" / "runtime.json"


def discussions_service_name(host_name: str) -> str:
    return f"campo-discussions-{host_name}.service"


def _python_executable(repo_root: Path) -> str:
    venv_python = repo_root / ".venv" / "bin" / "python"
    if venv_python.is_file():
        return str(venv_python)
    return sys.executable or "/usr/bin/python3"


def discussions_runtime_manifest(config: HostConfig) -> dict[str, Any]:
    """Build a secret-free JSON manifest describing runtime endpoints and files."""
    disc = config.zulip.discussions
    zulip_api = resolve_zulip_api_url(config)
    participants: list[dict[str, Any]] = []
    for profile in config.hermes.profiles:
        if profile.zulip is None or not profile.zulip.enabled:
            continue
        participants.append(
            {
                "id": profile.id,
                "name": profile.name,
                "role": profile.role,
                "zulip_email": profile.zulip.email,
                "zulip_env_file": (
                    str(profile.zulip.env_file) if profile.zulip.env_file else None
                ),
                "hermes_url": f"http://{config.hermes.listen_host}:{profile.port}",
                "hermes_env_file": str(
                    config.state_dir / "hermes" / profile.id / "gateway.env"
                ),
            }
        )
    poster_id = disc.moderator_poster_profile or participants[0]["id"]
    # Fall back to delivery.env_file when paperclip_env_file is omitted so hosts
    # that already share Paperclip owner credentials for PR delivery do not have
    # to duplicate the same 0600 file path in YAML.
    pc_env = disc.paperclip_env_file or config.delivery.env_file
    return {
        "host_name": config.name,
        "state_dir": str(config.state_dir / "discussions"),
        "zulip_public_url": config.zulip.url,
        "zulip_api_url": zulip_api,
        "zulip_host_header": extract_host_header(config.zulip.url, zulip_api),
        "streams": list(disc.streams or config.zulip.streams),
        "human_emails": list(disc.allowed_users or config.zulip.allowed_users),
        "moderator_poster_profile": poster_id,
        "moderator": resolve_moderator_target(config),
        "paperclip": {
            "api_url": f"http://127.0.0.1:{config.paperclip.port}",
            "public_url": config.paperclip.public_url,
            "company_id": config.paperclip.company_id or "",
            "env_file": str(pc_env) if pc_env is not None else None,
        },
        "policy": {
            "default_mode": disc.default_mode,
            "default_min_rounds": disc.default_min_rounds,
            "default_max_turns": disc.default_max_turns,
            "hard_max_turns": disc.hard_max_turns,
            "round_one_timeout_seconds": disc.round_one_timeout_seconds,
            "turn_timeout_seconds": disc.turn_timeout_seconds,
            "poll_interval_seconds": disc.poll_interval_seconds,
        },
        "participants": participants,
    }


def discussions_service_unit(config: HostConfig, repo_root: Path) -> str:
    """Render a persistent user systemd service watching Zulip for roundtables."""
    python_bin = _python_executable(repo_root)
    manifest_path = discussions_runtime_path(config)
    argv = [
        python_bin,
        "-m",
        "control_plane.host.discussions_cli",
        "watch",
        "--runtime",
        str(manifest_path),
    ]
    return render_service(
        ServiceSpec(
            description=f"Watch Zulip for moderated Campo roundtables ({config.name})",
            service_type="simple",
            after=("network-online.target",),
            working_directory=repo_root,
            exec_start=shlex.join(argv),
            restart="on-failure",
            restart_sec=5,
            wanted_by="default.target",
        )
    )


def render_discussions_assets(
    config: HostConfig, unit_dir: Path, repo_root: Path
) -> tuple[list[str], Path | None]:
    """Write `runtime.json` (`0600`) and the roundtable watcher systemd unit."""
    if not config.zulip.discussions.enabled:
        return [], None
    manifest_path = discussions_runtime_path(config)
    atomic_write_json(manifest_path, discussions_runtime_manifest(config), mode=0o600)
    unit_dir.mkdir(parents=True, exist_ok=True)
    unit_name = discussions_service_name(config.name)
    (unit_dir / unit_name).write_text(
        discussions_service_unit(config, repo_root), encoding="utf-8"
    )
    return [unit_name], manifest_path
