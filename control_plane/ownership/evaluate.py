"""Resolve ownership evidence into a non-blocking decision."""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any
from urllib.parse import quote

from control_plane.ownership.evidence import (
    MAX_PARENT_DEPTH,
    _collect,
    _parent_ids,
    _project_values,
    _related_ids,
    _related_rows,
)
from control_plane.ownership.model import (
    ALLOW,
    DONE_STATUSES,
    EXCLUDED,
    STRONG_SOURCES,
    UNCERTAIN,
    Call,
    Decision,
    Policy,
    _Evidence,
    _values,
    policy_from,
)


def _unknown_team_decision(current: str, evidence: _Evidence) -> Decision | None:
    if not evidence.unknown:
        return None
    return Decision(
        UNCERTAIN,
        current,
        ("ownership_evidence_unavailable",),
        tuple(sorted(evidence.unknown)),
    )


def _assignee_only_decision(
    current: str, evidence: _Evidence, teams: set[str]
) -> Decision | None:
    if not teams or not all(
        evidence.signals[name] <= {"assignee", "linked_assignee"} for name in teams
    ):
        return None
    if evidence.operator_assignee:
        return Decision(
            UNCERTAIN,
            current,
            ("operator_assignee_is_not_ownership",),
            tuple(sorted(evidence.assignees)),
        )
    return Decision(UNCERTAIN, current, ("ownership_unknown",), ())


def _team_decision(current: str, owner: str, evidence: _Evidence) -> Decision:
    if owner != current:
        return Decision(
            EXCLUDED,
            current,
            (f"other_team:{owner}",),
            tuple(sorted(evidence.signals)),
        )
    if evidence.missing:
        return Decision(
            UNCERTAIN,
            current,
            ("ownership_evidence_unavailable",),
            tuple(sorted(evidence.missing)),
        )
    return Decision(ALLOW, current, ("owned",), tuple(sorted(evidence.signals)))


def _resolve(current: str, evidence: _Evidence, policy: Policy) -> Decision:
    excluded = {
        project
        for project in evidence.projects
        if project.casefold()
        in {entry.casefold() for entry in policy.excluded_projects}
    }
    if excluded:
        return Decision(
            EXCLUDED, current, ("excluded_project",), tuple(sorted(excluded))
        )
    unknown = _unknown_team_decision(current, evidence)
    if unknown:
        return unknown
    teams = {name for name in evidence.signals if name in policy.teams}
    strong = {name for name in teams if evidence.signals[name] & STRONG_SOURCES}
    # Discount a direct current-team candidate assignee under another team's
    # strong signal so a misleading assignment cannot defeat an exclusion.
    # Other-team direct assignees and parent/linked assignees stay conflicting:
    # discounting other-team assignees would fail open (allow) on an
    # owned-project issue assigned to another team.
    strong_owner = next(iter(strong)) if len(strong) == 1 else ""
    conflict = len(strong) > 1 or (
        len(teams) > 1
        and len(strong) == 1
        and any(
            evidence.signals[name]
            - ({"assignee"} if strong_owner != current and name == current else set())
            for name in teams - strong
        )
    )
    if conflict or (len(teams) > 1 and not strong):
        return Decision(
            UNCERTAIN,
            current,
            ("conflicting_ownership",),
            tuple(sorted(evidence.signals)),
        )
    if strong:
        return _team_decision(current, next(iter(strong)), evidence)
    assignee_only = _assignee_only_decision(current, evidence, teams)
    if assignee_only:
        return assignee_only
    if teams:
        return _team_decision(current, next(iter(teams)), evidence)
    if evidence.missing:
        return Decision(
            UNCERTAIN,
            current,
            ("ownership_evidence_unavailable",),
            tuple(sorted(evidence.missing)),
        )
    if evidence.operator_assignee:
        return Decision(
            UNCERTAIN,
            current,
            ("operator_assignee_is_not_ownership",),
            tuple(sorted(evidence.assignees)),
        )
    return Decision(UNCERTAIN, current, ("ownership_unknown",), ())


def evaluate(  # noqa: PLR0913 -- issue, policy, team and optional evidence inputs
    issue: Mapping[str, Any],
    value: Policy | Mapping[str, Any] | None,
    team: str,
    *,
    repository: str = "",
    related: Mapping[str, Mapping[str, Any]] | None = None,
    assignee: str = "",
) -> Decision:
    """Decide whether one candidate may be claimed or delegated to `team`."""
    policy = policy_from(value)
    if policy is None:
        return Decision(ALLOW)
    current = team or policy.default_team
    if current not in policy.teams:
        return Decision(UNCERTAIN, current, ("ownership_team_unknown",))
    context = dict(issue)
    if repository and not _values(context.get("repository")):
        context["repository"] = repository
    if assignee and not _values(context.get("assigneeAgentId")):
        context["assigneeAgentId"] = assignee
    evidence = _Evidence()
    _collect(
        context,
        policy,
        evidence,
        source="structured",
        context_source="contextual_evidence",
    )
    related_rows, parent_walk_truncated = _related_rows(
        context, related or {}, policy.signals
    )
    if parent_walk_truncated:
        evidence.missing.add("parent_walk_limit")
    for row, is_parent in related_rows:
        if not is_parent and str(row.get("status") or "").casefold() in DONE_STATUSES:
            continue
        evidence.projects.update(_values(_project_values(row)))
        if (is_parent and "parent_initiative" not in policy.signals) or (
            not is_parent and "linked_active_work" not in policy.signals
        ):
            continue
        _collect(
            row,
            policy,
            evidence,
            source="parent_initiative" if is_parent else "linked_active_work",
            context_source="contextual_evidence",
        )
    return _resolve(current, evidence, policy)


def _classify_reference(identifier: str) -> str:
    """Classify a related-issue reference as 'skip', 'invalid', or 'local'."""
    if not identifier:
        return "skip"
    # Genuine external URLs and cross-repository owner/repo#number links
    # do not exist in the local Paperclip API, so skip them without a fetch.
    if identifier.startswith(("http://", "https://")) or (
        ".." not in identifier
        and re.fullmatch(r"[A-Za-z0-9._-]+/[A-Za-z0-9._-]+#[0-9]+", identifier)
    ):
        return "skip"
    # Reject path traversal (including ../paths), slashes, hashes, query
    # strings, percent-encoding, backslashes, whitespace, and control chars
    # before fetching from the local API.
    if ".." in identifier or not re.fullmatch(
        r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", identifier
    ):
        return "invalid"
    return "local"


def _fetch_related(  # noqa: C901 -- bounded graph roles and failure handling
    api: Call, issue: Mapping[str, Any], policy: Policy
) -> tuple[dict[str, Mapping[str, Any]], set[str]]:
    """Fetch local linked rows and a bounded ancestor chain."""
    related: dict[str, Mapping[str, Any]] = {}
    missing: set[str] = set()
    parent_ids = (
        set(_parent_ids(issue)) if "parent_initiative" in policy.signals else set()
    )
    linked_ids = (
        _related_ids(issue, frozenset({"linked_active_work"}))
        if "linked_active_work" in policy.signals
        else set()
    )
    # The role matters: a closed linked row is ignored, but the same row can
    # still be a real parent of active work and must be traversed in that role.
    pending = [(identifier, 0, False) for identifier in sorted(linked_ids)]
    pending += [(identifier, 0, True) for identifier in sorted(parent_ids)]
    pending.sort(key=lambda entry: (entry[0], entry[2]))
    # BFS visits the shallowest depth first, so deduplicate by (identifier, is_parent)
    # without depth to prevent parent cycles and shared ancestors from triggering false
    # parent_walk_limit failures.
    queued = {(identifier, is_parent) for identifier, _depth, is_parent in pending}
    index = 0
    while index < len(pending):
        identifier, depth, is_parent = pending[index]
        index += 1
        kind = _classify_reference(identifier)
        if kind == "skip":
            continue
        if kind == "invalid":
            missing.add("invalid_reference")
            continue
        try:
            row = related.get(identifier)
            if row is None:
                row = api(f"/api/issues/{quote(identifier, safe='')}")
                if not isinstance(row, Mapping):
                    missing.add(identifier)
                    continue
                related[identifier] = row
        except Exception:
            missing.add(identifier)
            continue
        if "parent_initiative" not in policy.signals:
            continue
        if not is_parent and str(row.get("status") or "").casefold() in DONE_STATUSES:
            continue
        unseen = [parent for parent in _parent_ids(row) if (parent, True) not in queued]
        if not unseen:
            continue
        if depth >= MAX_PARENT_DEPTH:
            missing.add("parent_walk_limit")
            continue
        for parent in unseen:
            pending.append((parent, depth + 1, True))
            queued.add((parent, True))
    return related, missing


def check(  # noqa: PLR0913 -- API, policy, issue, team and optional evidence inputs
    api: Call,
    value: Policy | Mapping[str, Any] | None,
    issue: Mapping[str, Any],
    team: str,
    *,
    repository: str = "",
    assignee: str = "",
) -> Decision:
    """Evaluate a candidate, fetching only local parent/linked issue evidence.

    Evidence failures never trigger a write. If no other decision is decisive, the
    result is uncertain so the lead can move on without a queue-blocking wait.
    """
    policy = policy_from(value)
    if policy is None:
        return Decision(ALLOW)
    related, missing = _fetch_related(api, issue, policy)
    decision = evaluate(
        issue,
        policy,
        team,
        repository=repository,
        related=related,
        assignee=assignee,
    )
    if missing:
        reasons = tuple(
            dict.fromkeys((*decision.reasons, "ownership_evidence_unavailable"))
        )
        evidence = tuple(dict.fromkeys((*decision.evidence, *sorted(missing))))
        if decision.status == ALLOW:
            decision = Decision(UNCERTAIN, decision.team, reasons, evidence)
        else:
            decision = Decision(decision.status, decision.team, reasons, evidence)
    return decision
