"""Pluggable Git host provider package (Forgejo and GitHub built in)."""

from pathlib import Path
from typing import Any

from control_plane.git_provider.forgejo import ForgejoProvider
from control_plane.git_provider.github import DEFAULT_ORIGIN as GITHUB_DEFAULT_ORIGIN
from control_plane.git_provider.github import GitHubProvider
from control_plane.git_provider.protocol import (
    GitProvider,
    ProviderFactory,
    create_provider,
    register_provider,
    resolve_token,
    supported_providers,
)

register_provider("forgejo", ForgejoProvider)
register_provider("github", GitHubProvider)


def provider_from_cli(
    kind: str,
    git_url: str | None = None,
    *,
    token_file: Path | None = None,
    **options: Any,
) -> GitProvider:
    """Build a Git host provider from CLI arguments and private token sources."""
    key = kind.strip().lower()
    origin = git_url or (GITHUB_DEFAULT_ORIGIN if key == "github" else "")
    if not origin:
        raise ValueError(f"--git-url is required for {key}")
    token = resolve_token(key, token_file=token_file)
    return create_provider(key, origin, token, **options)


__all__ = [
    "GITHUB_DEFAULT_ORIGIN",
    "ForgejoProvider",
    "GitHubProvider",
    "GitProvider",
    "ProviderFactory",
    "create_provider",
    "provider_from_cli",
    "register_provider",
    "resolve_token",
    "supported_providers",
]
