"""Git host and credential settings for connected deployments."""

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from control_plane.host.git_ca import validate_ca

GIT_PROVIDER_KINDS = ("none", "github", "forgejo")


def _mapping(value: Any, allowed: set[str], label: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError(f"{label} must be a mapping")
    if extra := sorted(set(value) - allowed):
        raise ValueError(f"{label} has unknown keys: {', '.join(extra)}")
    return value


def _text(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} must be a non-empty string")
    cleaned = value.strip()
    if any(ch in cleaned for ch in ("\n", "\r")):
        raise ValueError(f"{label} must be a single line")
    return cleaned


def _opt_text(data: dict[str, Any], key: str, prefix: str) -> str | None:
    return _text(data[key], f"{prefix}.{key}") if key in data else None


def _opt_path(
    data: dict[str, Any], key: str, base_dir: Path, prefix: str
) -> Path | None:
    if key not in data:
        return None
    resolved = Path(_text(data[key], f"{prefix}.{key}")).expanduser()
    return resolved if resolved.is_absolute() else (base_dir / resolved).resolve()


@dataclass(frozen=True)
class GitProviderConfig:
    kind: str = "none"
    url: str = ""
    repository: str = ""
    token_env: str | None = None
    token_file: Path | None = None
    agent_token_file: Path | None = None
    ca_file: Path | None = None


def parse_git_provider(raw: Any, base_dir: Path) -> GitProviderConfig:
    if raw is None:
        return GitProviderConfig()
    data = _mapping(
        raw,
        {
            "kind",
            "url",
            "repository",
            "token_env",
            "token_file",
            "agent_token_file",
            "ca_file",
        },
        "git_provider",
    )
    kind = data.get("kind", "none")
    if kind not in GIT_PROVIDER_KINDS:
        raise ValueError(
            f"git_provider.kind must be one of {', '.join(GIT_PROVIDER_KINDS)}"
        )
    if "agent_token_file" in data and kind != "forgejo":
        raise ValueError("git_provider.agent_token_file requires kind: forgejo")
    if kind == "none":
        return GitProviderConfig(kind="none")
    default_url = "https://api.github.com" if kind == "github" else ""
    url = _text(data.get("url", default_url), "git_provider.url")
    raw_repo = data.get("repository")
    repo = _text(raw_repo, "git_provider.repository") if raw_repo is not None else ""
    if repo and "/" not in repo:
        raise ValueError("git_provider.repository must be in owner/repo format")
    token_env = _opt_text(data, "token_env", "git_provider")
    token_file = _opt_path(data, "token_file", base_dir, "git_provider")
    agent = _opt_path(data, "agent_token_file", base_dir, "git_provider")
    if (
        agent
        and token_file
        and (
            agent.resolve() == token_file.resolve()
            or (agent.exists() and token_file.exists() and agent.samefile(token_file))
        )
    ):
        raise ValueError(
            "git_provider.agent_token_file must be separate from token_file"
        )
    return GitProviderConfig(
        agent_token_file=agent,
        ca_file=validate_ca(_opt_path(data, "ca_file", base_dir, "git_provider"), url),
        kind=kind,
        url=url,
        repository=repo,
        token_env=token_env,
        token_file=token_file,
    )
