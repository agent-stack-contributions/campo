"""What every deployment adapter reports, whichever system answers.

The deployment system stays the authority. An adapter only asks it and passes the
answer on; it keeps no list of allowed services. Permission to deploy is never a
decision to release: that stays with the team.
"""

from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol

# Read access, building and deploying are separate questions. A target that is visible
# in one answer proves nothing about the other two.
CAPABILITIES = ("read", "build", "deploy")


class Answer(StrEnum):
    ALLOWED = "allowed"
    DENIED = "denied"
    UNKNOWN = "unknown"  # no safe way to ask, or the question itself failed


@dataclass(frozen=True)
class Check:
    capability: str
    answer: Answer
    # The provider's own words, kept unchanged.
    provider_decision: str
    # The exact permission to ask an operator for, when a missing one is the cause.
    missing: str | None = None


class ProviderError(Exception):
    """The provider refused or failed a question that has no per-target answer."""

    def __init__(self, check: Check) -> None:
        super().__init__(check.provider_decision)
        self.check = check


class DeployProvider(Protocol):
    def identity(self) -> str | None:
        """Return who the provider says we are, or None when it won't say."""

    def list_targets(self, environment: str) -> list[str]:
        """Return the targets visible in `environment`. Raise ProviderError."""

    def check(self, environment: str, target: str, capability: str) -> Check:
        """Ask about one capability without changing or running anything."""

    def hold(self, environment: str, target: str) -> str | None:
        """Return why a person has held this target, or None. Raise ProviderError."""

    def deploy(self, environment: str, target: str, images: list[str]) -> Check:
        """Deploy. ALLOWED means accepted; UNKNOWN means it may or may not have run."""
