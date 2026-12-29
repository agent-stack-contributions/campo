"""Shared data types, exceptions, and protocols for field feedback."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, Protocol


class FieldFeedbackError(RuntimeError):
    """An input, scan, or delivery error that must stop the operation."""


class FormError(FieldFeedbackError):
    """The issue form or rendered body does not have the required structure."""


class ScanError(FieldFeedbackError):
    """A submission did not pass every required scan."""


class DeliveryOutcomeUnknown(FieldFeedbackError):
    """The request may have created an issue, so a retry needs a manual check."""


@dataclass(frozen=True)
class FormField:
    """One identifiable field in a GitHub issue form."""

    id: str
    label: str
    required: bool = False
    option_label: str | None = None


@dataclass(frozen=True)
class CompanyData:
    """Private deployment values; never serialize this object into a report."""

    names: tuple[str, ...] = ()
    hostnames: tuple[str, ...] = ()
    addresses: tuple[str, ...] = ()
    ticket_patterns: tuple[str, ...] = ()


@dataclass(frozen=True)
class ScanFinding:
    """A safe finding description with no matched secret or company value."""

    category: str
    line: int | None = None


@dataclass(frozen=True)
class ScanResult:
    """The combined result of company-data and maintained secret scans."""

    findings: tuple[ScanFinding, ...] = ()
    error: str | None = None

    @property
    def clean(self) -> bool:
        """Only an explicit, error-free, finding-free result is clean."""
        return self.error is None and not self.findings


@dataclass(frozen=True)
class PreparedSubmission:
    """Text and the scan that applies to that exact text."""

    title: str
    body: str
    headings: tuple[str, ...]
    scan: ScanResult
    scanned_text: str = field(repr=False, compare=False)


class IssueTransport(Protocol):
    """The only external operation this skill is allowed to perform."""

    def create_issue(self, repo: str, title: str, body: str) -> Mapping[str, Any]:
        """Create one issue, without labels, assignees, or any code operation."""


Scanner = Callable[[str], ScanResult]
