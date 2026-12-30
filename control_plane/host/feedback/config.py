"""Validate host feedback settings and derive its private tenant denylist."""

from __future__ import annotations

import ipaddress
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from control_plane.common.constants import validate_slug
from control_plane.host.feedback.tenants import TenantDenylist

if TYPE_CHECKING:
    from control_plane.host.config import HermesConfig, HermesProfile

# A high loopback port avoids the usual Hermes and Paperclip listeners. A
# collision prevents the bridge from starting; test URL rendering and port
# collisions before changing it.
DEFAULT_FEEDBACK_PORT = 8765
# Four writes per UTC day bound GitHub and operator load while allowing a small
# review batch. The maximum of 20 limits the impact of a misconfiguration.
# Test UTC rollover and uncertain outcomes before changing either value.
DEFAULT_DAILY_LIMIT = 4
MAX_DAILY_LIMIT = 20
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_REPOSITORY = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_CAPABILITY_HASH = re.compile(r"^[0-9a-f]{64}$")


@dataclass(frozen=True)
class FeedbackConfig:  # pylint: disable=too-many-instance-attributes
    """Optional host-only platform feedback bridge settings."""

    enabled: bool = False
    repository: str = ""
    token_file: Path | None = None
    mode: str = "review"
    port: int = DEFAULT_FEEDBACK_PORT
    listen_host: str = "127.0.0.1"
    api_url: str = "https://api.github.com"
    daily_limit: int = DEFAULT_DAILY_LIMIT
    profiles: tuple[str, ...] = ()
    roles: tuple[str, ...] = ()
    blocked_terms: tuple[str, ...] = ()


def _mapping(value: Any, allowed: set[str], label: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError(f"{label} must be a mapping")
    extra = sorted(set(value) - allowed)
    if extra:
        raise ValueError(f"{label} has unknown keys: {', '.join(extra)}")
    return value


def _text(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} must be a non-empty string")
    cleaned = value.strip()
    if any(ch in cleaned for ch in ("\n", "\r")):
        raise ValueError(f"{label} must be a single line")
    return cleaned


def _path(value: Any, base_dir: Path, label: str) -> Path:
    raw = _text(value, label)
    resolved = Path(raw).expanduser()
    return resolved if resolved.is_absolute() else (base_dir / resolved).resolve()


def _port(value: Any, label: str) -> int:
    if type(value) is not int or not 1024 <= value <= 65535:
        raise ValueError(f"{label} must be an integer between 1024 and 65535")
    return value


def _api_url(value: Any) -> str:
    cleaned = _text(value, "feedback.api_url")
    parsed = urlsplit(cleaned)
    try:
        port = parsed.port
    except ValueError as error:
        raise ValueError("feedback.api_url has an invalid port") from error
    host = parsed.hostname
    is_github = (
        parsed.scheme == "https" and host == "api.github.com" and port in {None, 443}
    )
    is_loopback = parsed.scheme in {"http", "https"} and host in LOOPBACK_HOSTS
    if (
        not parsed.netloc
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
        or parsed.path not in {"", "/"}
        or not (is_github or is_loopback)
    ):
        raise ValueError("feedback.api_url must be a credential-free GitHub API URL")
    return cleaned.rstrip("/")


def _selection(value: Any, label: str) -> tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, list) or not value:
        raise ValueError(f"{label} must be a non-empty list")
    result: list[str] = []
    for index, item in enumerate(value):
        if item == "*":
            if len(value) != 1:
                raise ValueError(f"{label} wildcard must be the only entry")
            result.append("*")
            continue
        if not isinstance(item, str):
            raise ValueError(f"{label}[{index}] must be a string")
        result.append(validate_slug(item, f"{label}[{index}]"))
    if len(set(result)) != len(result):
        raise ValueError(f"{label} contains duplicate entries")
    return tuple(result)


def _terms(value: Any) -> tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, list):
        raise ValueError("feedback.blocked_terms must be a list")
    result: list[str] = []
    for index, item in enumerate(value):
        term = _text(item, f"feedback.blocked_terms[{index}]")
        if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in term):
            raise ValueError(
                "feedback.blocked_terms must not contain control characters"
            )
        result.append(term)
    if len({term.casefold() for term in result}) != len(result):
        raise ValueError("feedback.blocked_terms contains duplicate entries")
    return tuple(result)


def _listen_host(value: Any, runtime: str, hermes_listen_host: str) -> str:
    default = hermes_listen_host if runtime == "container" else "127.0.0.1"
    host = _text(value if value is not None else default, "feedback.listen_host")
    # A container cannot reach a host listener bound only to 127.0.0.1 through
    # host.docker.internal. In container mode, explicitly reject loopback and
    # require the same private non-loopback Docker gateway address as Hermes.
    if runtime == "container":
        if host != hermes_listen_host:
            raise ValueError(
                "container mode feedback.listen_host must match private "
                "non-loopback hermes.listen_host"
            )
        try:
            address = ipaddress.ip_address(host)
        except ValueError as error:
            raise ValueError(
                "feedback.listen_host must be a private non-loopback Docker gateway IP"
            ) from error
        if (
            host in LOOPBACK_HOSTS
            or not address.is_private
            or address.is_loopback
            or address.is_unspecified
        ):
            raise ValueError(
                "container mode feedback.listen_host must be a private "
                "non-loopback Docker gateway IP"
            )
        return host
    if host in LOOPBACK_HOSTS:
        return host
    raise ValueError(
        "feedback.listen_host must be loopback; container mode must use the "
        "private Docker gateway configured as hermes.listen_host"
    )


def parse_feedback_config(
    raw: Any,
    base_dir: Path,
    *,
    runtime: str = "host",
    hermes_listen_host: str = "127.0.0.1",
    reserved_ports: frozenset[int] = frozenset(),
) -> FeedbackConfig:
    """Parse optional top-level ``feedback:`` configuration, failing closed."""
    if raw is None:
        return FeedbackConfig()
    data = _mapping(
        raw,
        {
            "enabled",
            "repository",
            "token_file",
            "mode",
            "port",
            "listen_host",
            "api_url",
            "daily_limit",
            "profiles",
            "roles",
            "blocked_terms",
        },
        "feedback",
    )
    enabled = data.get("enabled", True)
    if type(enabled) is not bool:
        raise ValueError("feedback.enabled must be true or false")
    if not enabled:
        return FeedbackConfig()
    repository = _text(data.get("repository"), "feedback.repository")
    if not _REPOSITORY.fullmatch(repository) or any(
        part in {".", ".."} for part in repository.split("/")
    ):
        raise ValueError("feedback.repository must be in owner/repo format")
    token_file = _path(data.get("token_file"), base_dir, "feedback.token_file")
    mode = _text(data.get("mode", "review"), "feedback.mode")
    if mode not in {"review", "publish"}:
        raise ValueError("feedback.mode must be review or publish")
    port = _port(data.get("port", DEFAULT_FEEDBACK_PORT), "feedback.port")
    if port in reserved_ports:
        raise ValueError(f"feedback.port collides with another host service ({port})")
    daily_limit = data.get("daily_limit", DEFAULT_DAILY_LIMIT)
    if type(daily_limit) is not int or not 1 <= daily_limit <= MAX_DAILY_LIMIT:
        raise ValueError("feedback.daily_limit must be an integer between 1 and 20")
    if "profiles" in data or "roles" in data:
        profiles = _selection(data.get("profiles"), "feedback.profiles")
        roles = _selection(data.get("roles"), "feedback.roles")
        if not profiles and not roles:
            raise ValueError("feedback must select at least one profile or role")
    else:
        # Least privilege by default; operators can explicitly select all profiles.
        profiles, roles = (), ("lead", "architecture", "architect")
    return FeedbackConfig(
        enabled=True,
        repository=repository,
        token_file=token_file,
        mode=mode,
        port=port,
        listen_host=_listen_host(data.get("listen_host"), runtime, hermes_listen_host),
        api_url=_api_url(data.get("api_url", "https://api.github.com")),
        daily_limit=daily_limit,
        profiles=profiles,
        roles=roles,
        blocked_terms=_terms(data.get("blocked_terms")),
    )


def _manifest_listen_host(value: Any) -> str:
    host = _text(value, "feedback.listen_host")
    if host in LOOPBACK_HOSTS:
        return host
    try:
        address = ipaddress.ip_address(host)
    except ValueError as error:
        raise ValueError(
            "feedback.listen_host is not a private or loopback address"
        ) from error
    if not address.is_private or address.is_unspecified:
        raise ValueError("feedback.listen_host is not a private or loopback address")
    return host


def _manifest_allowed(value: Any) -> dict[str, str]:
    if not isinstance(value, dict) or not value:
        raise ValueError("feedback.allowed_profiles must be a non-empty mapping")
    allowed: dict[str, str] = {}
    for profile_id, role in value.items():
        if not isinstance(profile_id, str) or not isinstance(role, str):
            raise ValueError("feedback.allowed_profiles must contain strings")
        allowed[validate_slug(profile_id, "feedback profile")] = validate_slug(
            role, "feedback role"
        )
    return allowed


def _manifest_denylist(value: Any) -> TenantDenylist:
    private = _mapping(value, {"names", "hostnames", "addresses"}, "feedback denylist")
    lists: dict[str, tuple[str, ...]] = {}
    for key in ("names", "hostnames", "addresses"):
        item = private.get(key, [])
        if not isinstance(item, list) or any(
            not isinstance(entry, str) or not entry.strip() for entry in item
        ):
            raise ValueError(f"feedback denylist.{key} must be a string list")
        lists[key] = tuple(entry.strip() for entry in item)
    return TenantDenylist(**lists)


def _manifest_capabilities(value: Any) -> dict[str, str]:
    if not isinstance(value, dict) or not value:
        raise ValueError("feedback capability_hashes must be a non-empty mapping")
    capabilities: dict[str, str] = {}
    for profile_id, digest in value.items():
        if not isinstance(profile_id, str) or not isinstance(digest, str):
            raise ValueError("feedback capability_hashes must contain strings")
        if not _CAPABILITY_HASH.fullmatch(digest):
            raise ValueError("feedback capability hashes must be SHA-256 hex")
        capabilities[validate_slug(profile_id, "feedback profile")] = digest
    return capabilities


@dataclass(frozen=True)
class FeedbackRuntimeConfig:  # pylint: disable=too-many-instance-attributes
    """Secret-free service manifest plus the path to the host-only PAT file."""

    repository: str
    token_file: Path
    mode: str
    api_url: str
    daily_limit: int
    listen_host: str
    port: int
    allowed_profiles: dict[str, str]
    denylist: TenantDenylist
    state_dir: Path
    capability_hashes: dict[str, str]
    gitleaks_executable: str = "gitleaks"

    @classmethod
    def from_manifest(cls, path: Path) -> FeedbackRuntimeConfig:
        """Load and validate the generated host-only runtime manifest."""
        try:
            raw: Any = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, ValueError) as error:
            raise ValueError("feedback runtime manifest could not be read") from error
        data = _mapping(
            raw,
            {
                "repository",
                "token_file",
                "mode",
                "api_url",
                "daily_limit",
                "listen_host",
                "port",
                "allowed_profiles",
                "denylist",
                "state_dir",
                "capability_hashes",
                "gitleaks_executable",
            },
            "feedback runtime",
        )
        repository = _text(data.get("repository"), "feedback.repository")
        if not _REPOSITORY.fullmatch(repository):
            raise ValueError("feedback.repository must be in owner/repo format")
        mode = _text(data.get("mode"), "feedback.mode")
        if mode not in {"review", "publish"}:
            raise ValueError("feedback.mode must be review or publish")
        daily_limit = data.get("daily_limit")
        if type(daily_limit) is not int or not 1 <= daily_limit <= MAX_DAILY_LIMIT:
            raise ValueError("feedback.daily_limit must be an integer between 1 and 20")
        port = _port(data.get("port"), "feedback.port")
        listen_host = _manifest_listen_host(data.get("listen_host"))
        allowed = _manifest_allowed(data.get("allowed_profiles"))
        denylist = _manifest_denylist(data.get("denylist"))
        capabilities = _manifest_capabilities(data.get("capability_hashes"))
        gitleaks_executable = _text(
            data.get("gitleaks_executable", "gitleaks"),
            "feedback.gitleaks_executable",
        )
        if (
            gitleaks_executable != "gitleaks"
            and not Path(gitleaks_executable).is_absolute()
        ):
            raise ValueError(
                "feedback.gitleaks_executable must be an absolute path or gitleaks"
            )
        token_file = Path(_text(data.get("token_file"), "feedback.token_file"))
        state_dir = Path(_text(data.get("state_dir"), "feedback.state_dir"))
        if not token_file.is_absolute() or not state_dir.is_absolute():
            raise ValueError("feedback runtime paths must be absolute")
        return cls(
            repository=repository,
            token_file=token_file,
            mode=mode,
            api_url=_api_url(data.get("api_url")),
            daily_limit=daily_limit,
            listen_host=listen_host,
            port=port,
            allowed_profiles=allowed,
            denylist=denylist,
            state_dir=state_dir,
            capability_hashes=capabilities,
            gitleaks_executable=gitleaks_executable,
        )


def parse_host_feedback(
    raw: Any,
    base_dir: Path,
    *,
    hermes: HermesConfig,
    paperclip_port: int,
) -> FeedbackConfig:
    """Validate feedback together with the other connected-host services."""
    feedback = parse_feedback_config(
        raw,
        base_dir,
        runtime=hermes.runtime,
        hermes_listen_host=hermes.listen_host,
        reserved_ports=frozenset(
            {profile.port for profile in hermes.profiles} | {paperclip_port}
        ),
    )
    if feedback.enabled:
        if not any(feedback_allowed(feedback, profile) for profile in hermes.profiles):
            raise ValueError("feedback must select at least one configured profile")
        if any("feedback" in profile.mcp_servers for profile in hermes.profiles):
            raise ValueError(
                "feedback conflicts with a profile mcp_servers.feedback entry"
            )
    return feedback


def feedback_allowed(config: FeedbackConfig, profile: HermesProfile) -> bool:
    """Return whether one profile may receive the narrow feedback tool."""
    if not config.enabled:
        return False
    if "*" in config.profiles or "*" in config.roles:
        return True
    return profile.id in config.profiles or profile.role in config.roles


def feedback_mcp_entry(
    config: FeedbackConfig, profile: HermesProfile, runtime: str
) -> dict[str, Any] | None:
    """Render only a URL and tool allowlist; never render a credential."""
    if not feedback_allowed(config, profile):
        return None
    host = "host.docker.internal" if runtime == "container" else config.listen_host
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    return {
        "url": f"http://{host}:{config.port}/mcp/{profile.id}",
        "headers": {"Authorization": "Bearer ${CAMPO_FEEDBACK_CAPABILITY}"},
        "tools": {
            "include": ["report_platform_issue"],
            "resources": False,
            "prompts": False,
        },
    }
