"""Facts every head-scoped write needs: one head of one pull request under its tracker."""

from dataclasses import dataclass
from typing import Any

from control_plane.delivery import states


def key(number: Any, head: str) -> str:
    """Repository-local head key. Paperclip writes add the repository slug."""
    # Keep heads.key repository-local to preserve existing comment markers
    # (`campo:delivery:PR-...`) and result keys. Paperclip deduplicates
    # `idempotencyKey` company-wide across projects rather than per `projectId`,
    # so callers writing Paperclip issues prepend the repository slug.
    return f"PR-{number}@{head}"


def author_agent(pull: dict[str, Any]) -> str:
    """The agent that authored the head, or "" when a person opened it."""
    return states.agent_of((pull.get("user") or {}).get("login", ""))


@dataclass(frozen=True)
class Head:
    """Facts every head-scoped write needs: the pull request, its head, its tracker."""

    pull: dict[str, Any]
    head: str
    where: dict[str, Any]
    children: tuple[dict[str, Any], ...] = ()

    @property
    def number(self) -> Any:
        """The pull request's number."""
        return self.pull["number"]

    def stamp(self, marker: str) -> str:
        """The comment marker for one transition on this head."""
        return f"campo:delivery:{key(self.number, self.head)}:{marker}"
