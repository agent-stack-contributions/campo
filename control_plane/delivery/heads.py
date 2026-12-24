"""Facts every head-scoped write needs: one head of one pull request under its tracker."""

from dataclasses import dataclass
from typing import Any

from control_plane.delivery import states


def key(number: Any, head: str) -> str:
    """The idempotency key of the task for one head of one pull request."""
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

    @property
    def number(self) -> Any:
        """The pull request's number."""
        return self.pull["number"]

    def stamp(self, marker: str) -> str:
        """The comment marker for one transition on this head."""
        return f"campo:delivery:{key(self.number, self.head)}:{marker}"
