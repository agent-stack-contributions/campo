"""Protocol and registry for pluggable Git host providers.

Campo uses plain-English `git_provider` terminology for the service that hosts
repositories, pull requests, reviews, and commit checks. Built-in providers cover
Forgejo (default for sandboxes) and GitHub; external or private providers can
register themselves via `register_provider` without forking core Campo.
"""

import os
from collections.abc import Callable
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

Row = dict[str, Any]


@runtime_checkable
class GitProvider(Protocol):
    """Read-only interface for pull requests, reviews, checks, and changed files."""

    def list_open_pulls(self, owner: str, repo: str) -> list[Row]:
        """Return every open pull request in `owner/repo`."""

    def get_pull(self, owner: str, repo: str, number: int) -> Row:
        """Return one pull request by number."""

    def list_reviews(self, owner: str, repo: str, number: int) -> list[Row]:
        """Return normalized pull-request reviews (`APPROVED`, `REQUEST_CHANGES`, ...)."""

    def list_statuses(self, owner: str, repo: str, sha: str) -> list[Row]:
        """Return normalized status/check rows with `context`, `status`, and `created_at`."""

    def get_combined_status(self, owner: str, repo: str, sha: str) -> Row:
        """Return `{"statuses": list_statuses(...)}` for combined-status callers."""

    def list_files(self, owner: str, repo: str, number: int) -> list[Row]:
        """Return the files changed by pull request `number`."""


ProviderFactory = Callable[..., GitProvider]
_REGISTRY: dict[str, ProviderFactory] = {}


def register_provider(kind: str, factory: ProviderFactory) -> None:
    """Register a Git host provider factory under a lowercase identifier."""
    key = kind.strip().lower()
    if not key:
        raise ValueError("git provider kind must be a non-empty string")
    _REGISTRY[key] = factory


def supported_providers() -> tuple[str, ...]:
    """Return the sorted names of all registered Git host providers."""
    return tuple(sorted(_REGISTRY))


def create_provider(kind: str, origin: str, token: str, **options: Any) -> GitProvider:
    """Instantiate a registered Git host provider by kind."""
    key = kind.strip().lower()
    factory = _REGISTRY.get(key)
    if factory is None:
        known = ", ".join(supported_providers()) or "(none)"
        raise ValueError(f"unsupported git_provider {kind!r}; expected one of: {known}")
    return factory(origin, token, **options)


def resolve_token(kind: str, token_file: Path | None = None) -> str:
    """Read a Git host token from a file or environment variable without logging it."""
    key = kind.strip().lower()
    if token_file is not None:
        token = token_file.read_text(encoding="utf-8").strip()
        if not token:
            raise ValueError(f"empty credential file: {token_file}")
        return token
    env_order = (
        ("CAMPO_GIT_TOKEN", "GITHUB_TOKEN")
        if key == "github"
        else ("CAMPO_GIT_TOKEN", "CAMPO_FORGEJO_TOKEN")
    )
    for var in env_order:
        value = os.environ.get(var, "").strip()
        if value:
            return value
    # Forgejo sandboxes serve private repos and always require a token. GitHub permits
    # unauthenticated reads on public repos, though at a 60 req/hr rate limit and with
    # HTTP 404 on private repos; retest both before requiring GITHUB_TOKEN unconditionally.
    if key == "github":
        return ""
    raise ValueError(
        f"missing credential: set {' or '.join(env_order)} or pass --git-token-file"
    )
