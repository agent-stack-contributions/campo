"""Ownership boundaries for autonomous discovery and delegation.

The policy is deliberately separate from Paperclip and Git hosts. Operators describe
teams once; callers supply issue-shaped mappings and, when needed, related issues.
No ticket allowlist is involved. A decision never writes to Paperclip: callers can
therefore skip before claiming, editing, delegating, or publishing.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote

Call = Callable[..., Any]

# Paperclip issue IDs are UUIDs or short alphanumeric identifiers/slugs (for
# example `CAM-123` or `issue-1`). Restricting interpolated IDs to at most 128
# characters from this set rejects traversal (`..`, `/`), query strings (`?`),
# percent-encoding (`%`), whitespace, and control characters before building
# `/api/issues/{id}`. Before relaxing this pattern, verify the relaxed form
# still cannot alter the URL path, query string, or headers.
_SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


def issue_path(raw_id: object) -> str | None:
    """Return a validated `/api/issues/{id}` path, or None if invalid or padded."""
    if not isinstance(raw_id, str) or raw_id != raw_id.strip():
        return None
    if not raw_id or ".." in raw_id or not _SAFE_ID.fullmatch(raw_id):
        return None
    return f"/api/issues/{quote(raw_id, safe='')}"


ALLOW = "allow"
EXCLUDED = "excluded"
UNCERTAIN = "uncertain"
SIGNALS = frozenset(
    {
        "parent_initiative",
        "linked_active_work",
        "repository_ownership",
        "contextual_evidence",
        "assignee",
    }
)
STRONG_SOURCES = frozenset({"structured", "linked_active_work", "parent_initiative"})
DONE_STATUSES = frozenset({"done", "cancelled", "canceled", "closed", "completed"})
PARENT_KEYS = ("parentId", "parentIssueId", "parent_id", "parentIssue_id")
LINKED_KEYS = (
    "relatedWork",
    "linkedActiveWork",
    "linkedIssues",
    "activeWork",
    "relatedIssues",
    "referencedIssueIdentifiers",
    "related_work",
    "linked_active_work",
    "linked_issues",
    "active_work",
    "related_issues",
    "referenced_issue_identifiers",
)


@dataclass(frozen=True)
class Team:
    """The operator-declared boundary of one team."""

    name: str
    remits: frozenset[str] = frozenset()
    repositories: frozenset[str] = frozenset()
    projects: frozenset[str] = frozenset()
    initiatives: frozenset[str] = frozenset()
    agent_ids: frozenset[str] = frozenset()


@dataclass(frozen=True)
class Policy:
    """Validated ownership settings, ready for pure evaluation."""

    teams: dict[str, Team]
    excluded_projects: frozenset[str] = frozenset()
    operator_ids: frozenset[str] = frozenset()
    signals: frozenset[str] = SIGNALS
    default_team: str = ""


@dataclass(frozen=True)
class Decision:
    """A private ownership verdict and the evidence behind it."""

    status: str
    team: str = ""
    reasons: tuple[str, ...] = ()
    evidence: tuple[str, ...] = ()

    def private(self) -> str:
        """Format a log line without issue text or a public ticket comment."""
        reasons = ",".join(self.reasons) or "none"
        evidence = ",".join(self.evidence) or "none"
        return f"status={self.status} team={self.team or 'unknown'} reasons={reasons} evidence={evidence}"


@dataclass
class _Evidence:
    signals: dict[str, set[str]] = field(default_factory=dict)
    projects: set[str] = field(default_factory=set)
    assignees: set[str] = field(default_factory=set)
    unknown: set[str] = field(default_factory=set)
    missing: set[str] = field(default_factory=set)
    operator_assignee: bool = False


def _object(value: object, keys: set[str], label: str) -> dict[str, Any]:
    if not isinstance(value, dict) or value.keys() - keys:
        raise ValueError(f"Invalid {label} mapping")
    return value


def _strings(value: object, label: str) -> list[str]:
    if value is None:
        return []
    if isinstance(value, (str, bytes)) or not isinstance(value, Sequence):
        raise ValueError(f"{label} must be a list of non-empty strings")
    if any(not isinstance(item, str) or not item.strip() for item in value):
        raise ValueError(f"{label} must be a list of non-empty strings")
    return sorted({item.strip() for item in value})


def _team(name: object, value: object) -> Team:
    if not isinstance(name, str) or not name.strip():
        raise ValueError("ownership team names must be non-empty strings")
    raw = _object(
        value,
        {"remits", "repositories", "projects", "initiatives", "agent_ids", "agents"},
        f"ownership team {name}",
    )
    agents = raw.get("agent_ids", raw.get("agents"))
    if raw.get("agent_ids") is not None and raw.get("agents") is not None:
        raise ValueError(f"ownership team {name} declares agents twice")
    return Team(
        name=name.strip(),
        remits=frozenset(_strings(raw.get("remits"), f"ownership team {name} remits")),
        repositories=frozenset(
            _strings(raw.get("repositories"), f"ownership team {name} repositories")
        ),
        projects=frozenset(
            _strings(raw.get("projects"), f"ownership team {name} projects")
        ),
        initiatives=frozenset(
            _strings(raw.get("initiatives"), f"ownership team {name} initiatives")
        ),
        agent_ids=frozenset(_strings(agents, f"ownership team {name} agent_ids")),
    )


def parse(value: object) -> dict[str, Any] | None:
    """Validate and normalize an operator's ownership block for staging."""
    if value is None:
        return None
    raw = _object(
        value,
        {"team", "teams", "excluded_projects", "operator_ids", "signals"},
        "ownership",
    )
    teams_value = raw.get("teams")
    if not isinstance(teams_value, dict) or not teams_value:
        raise ValueError("ownership.teams needs at least one team")
    teams = {name: _team(name, item) for name, item in teams_value.items()}
    if len({team.name.casefold() for team in teams.values()}) != len(teams):
        raise ValueError("ownership team names must be unique")
    normalized_teams = {
        team.name: {
            "remits": sorted(team.remits),
            "repositories": sorted(team.repositories),
            "projects": sorted(team.projects),
            "initiatives": sorted(team.initiatives),
            "agent_ids": sorted(team.agent_ids),
        }
        for team in teams.values()
    }
    signals = _strings(raw.get("signals", sorted(SIGNALS)), "ownership.signals")
    unknown_signals = set(signals) - SIGNALS
    if unknown_signals or not signals:
        raise ValueError("ownership.signals contains an unknown or empty signal set")
    default_team = raw.get("team", "")
    if not isinstance(default_team, str) or default_team.strip() != default_team:
        raise ValueError(
            "ownership.team must be a non-empty string without spaces at its edges"
        )
    if default_team and default_team not in normalized_teams:
        raise ValueError("ownership.team must match a configured team")
    return {
        "team": default_team,
        "teams": normalized_teams,
        "excluded_projects": _strings(
            raw.get("excluded_projects"), "ownership.excluded_projects"
        ),
        "operator_ids": _strings(raw.get("operator_ids"), "ownership.operator_ids"),
        "signals": signals,
    }


def policy_from(value: Policy | Mapping[str, Any] | None) -> Policy | None:
    """Accept either a validated policy or its staged mapping."""
    if value is None or isinstance(value, Policy):
        return value
    raw = parse(value)
    if raw is None:
        return None
    teams = {name: _team(name, item) for name, item in raw["teams"].items()}
    return Policy(
        teams=teams,
        excluded_projects=frozenset(raw["excluded_projects"]),
        operator_ids=frozenset(raw["operator_ids"]),
        signals=frozenset(raw["signals"]),
        default_team=raw["team"],
    )


IDENTIFIER_KEYS = ("id", "issueId", "slug", "full_name", "name", "identifier")


def _values(value: object) -> list[str]:
    """Collect every present identifier key from nested metadata mappings."""
    if value is None:
        return []
    if isinstance(value, Mapping):
        found: list[str] = []
        for key in IDENTIFIER_KEYS:
            if value.get(key) is not None:
                found.extend(_values(value[key]))
        return list(dict.fromkeys(found))
    if isinstance(value, (str, int)) and not isinstance(value, bool):
        text = str(value).strip()
        return [text] if text else []
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
        return list(dict.fromkeys(item for entry in value for item in _values(entry)))
    return []


def _first_id(value: object) -> list[str]:
    """Resolve a single primary identifier for parent or linked-issue lookups."""
    if value is None:
        return []
    if isinstance(value, Mapping):
        for key in IDENTIFIER_KEYS:
            found = _first_id(value.get(key))
            if found:
                return found
        return []
    if isinstance(value, (str, int)) and not isinstance(value, bool):
        text = str(value).strip()
        return [text] if text else []
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
        return [item for entry in value for item in _first_id(entry)]
    return []
