"""Collect issue, related-work, and contextual ownership evidence."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from typing import Any

from control_plane.ownership.model import (
    DONE_STATUSES,
    LINKED_KEYS,
    PARENT_KEYS,
    SIGNALS,
    Policy,
    _Evidence,
    _first_id,
    _values,
)

EMBEDDED_EVIDENCE_FIELDS = (
    "title",
    "description",
    "body",
    "team",
    "teamId",
    "project",
    "projectId",
    "repository",
    "repo",
    "initiative",
    "program",
    "remit",
    "workflow",
    "assigneeAgentId",
    "labels",
)
CONTEXT_KEY = re.compile(
    r"(?im)^\s*(initiative|program|research program|project|repository|repo|team|remit|workflow)\s*:\s*([^\n]+)"
)
REFERENCE_FIELDS = (
    "issueId",
    "issue_id",
    "targetIssueId",
    "target_issue_id",
    "relatedIssueId",
    "related_issue_id",
    "identifier",
)
# Bound ancestor traversal so a malformed or very deep issue graph cannot
# keep discovery reading forever. Reaching the bound is uncertain evidence.
# Before changing this value, test both sides of the bound: a chain deeper
# than the limit must stop within MAX_PARENT_DEPTH + 1 reads and return
# uncertain, and a chain at exactly the limit must still resolve from the
# evidence it reaches.
MAX_PARENT_DEPTH = 32

NESTED_REFERENCE_FIELDS = (
    "issue",
    "target",
    "targetIssue",
    "sourceIssue",
    "linkedIssue",
    "relatedIssue",
    "work",
)


def _labels(row: Mapping[str, Any]) -> list[str]:
    values: list[str] = []
    for label in _flatten(row.get("labels")):
        if isinstance(label, Mapping):
            values.extend(_values(label.get("name")))
        else:
            values.extend(_values(label))
    return values


def _text(row: Mapping[str, Any]) -> str:
    return "\n".join(
        str(row.get(key) or "") for key in ("title", "description", "body", "context")
    )


def _add_signal(evidence: _Evidence, team: str, source: str) -> None:
    evidence.signals.setdefault(team, set()).add(source)


def _matching_teams(policy: Policy, kind: str, folded: str) -> list[str]:
    attribute = {
        "project": "projects",
        "repository": "repositories",
        "initiative": "initiatives",
        "remit": "remits",
    }.get(kind)
    if attribute is not None:
        return [
            name
            for name, team in policy.teams.items()
            if folded in {entry.casefold() for entry in getattr(team, attribute)}
        ]
    if kind == "team":
        return [name for name in policy.teams if folded == name.casefold()]
    return []


def _record_kind(
    kind: str,
    value: object,
    source: str,
    policy: Policy,
    evidence: _Evidence,
) -> None:
    for item in _values(value):
        folded = item.casefold()
        if kind == "project":
            evidence.projects.add(item)
        matches = _matching_teams(policy, kind, folded)
        for name in matches:
            _add_signal(evidence, name, source)
        if kind == "team" and not matches and source != "contextual_evidence":
            # Only structured team fields and team: labels fail closed on an
            # unconfigured team; free-text "Team: ..." prose stays informational.
            # Never copy unconfigured team names or arbitrary labels into logs.
            evidence.unknown.add("team:unconfigured")


def _collect_assignees(
    row: Mapping[str, Any], source: str, policy: Policy, evidence: _Evidence
) -> None:
    values = _values(
        [
            row.get("assigneeAgentId"),
            row.get("assigneeUserId"),
            row.get("assignee"),
            row.get("assignedTo"),
            row.get("claimedBy"),
            row.get("claimedByAgentId"),
        ]
    )
    folded = {value.casefold() for value in values}
    operator_folded = {entry.casefold() for entry in policy.operator_ids}
    # Record only configured operator identifiers so arbitrary untrusted text
    # in assignedTo/claimedBy cannot leak into Decision.private().
    evidence.assignees.update(
        value for value in values if value.casefold() in operator_folded
    )
    if folded & operator_folded:
        evidence.operator_assignee = True
    # Keep parent and linked assignees out of STRONG_SOURCES while still
    # distinguishing them from a candidate assignee so another team claim conflicts.
    assignee_source = "assignee" if source == "structured" else "linked_assignee"
    for name, team in policy.teams.items():
        if folded & {entry.casefold() for entry in team.agent_ids}:
            evidence.signals.setdefault(name, set()).add(assignee_source)


def _collect_context(
    row: Mapping[str, Any], policy: Policy, evidence: _Evidence, source: str
) -> None:
    text = _text(row)
    for match in CONTEXT_KEY.finditer(text):
        kind = match.group(1).casefold()
        value = match.group(2).strip().strip(" \t.`\"'")
        if kind in {"program", "research program"}:
            kind = "initiative"
        elif kind in {"repo"}:
            kind = "repository"
        elif kind == "workflow":
            kind = "remit"
        _record_kind(kind, value, source, policy, evidence)
    # A configured initiative or remit can be mentioned in prose, not only in a
    # structured marker. This is deliberately weaker than a structured signal.
    # Prose matches require at least 3 characters: 1-2 character configured
    # names (e.g. "AI" or "x") would otherwise turn incidental prose into an
    # ownership signal. Shorter names still match through the structured and
    # context-key paths above, but never match in free prose.
    folded_text = text.casefold()
    for name, team in policy.teams.items():
        for phrase in (*team.initiatives, *team.remits):
            variants = {
                phrase.casefold(),
                phrase.casefold().replace("-", " "),
                phrase.casefold().replace("_", " "),
            }
            if any(
                re.search(r"(?<!\w)" + re.escape(variant) + r"(?!\w)", folded_text)
                for variant in variants
                if len(variant) >= 3
            ):
                # Word boundaries reject substrings such as `researcher` while
                # still recognizing a configured name in hyphenated prose.
                evidence.signals.setdefault(name, set()).add(source)


def _project_values(row: Mapping[str, Any]) -> list[object]:
    return [
        row.get("projectId"),
        row.get("project_id"),
        row.get("project"),
        row.get("projectSlug"),
    ]


def _collect(
    row: Mapping[str, Any],
    policy: Policy,
    evidence: _Evidence,
    *,
    source: str,
    context_source: str,
) -> None:
    related_source = source in {"linked_active_work", "parent_initiative"}
    # Exclusions are independent of optional evidence signals. Team attribution
    # below still honors the selected signals.
    evidence.projects.update(_values(_project_values(row)))
    if "parent_initiative" in policy.signals or source == "linked_active_work":
        _record_kind(
            "initiative",
            [
                row.get("initiative"),
                row.get("initiativeId"),
                row.get("program"),
                row.get("programId"),
                row.get("researchProgram"),
            ],
            source,
            policy,
            evidence,
        )
    if "repository_ownership" in policy.signals or related_source:
        _record_kind(
            "repository",
            [
                row.get("repository"),
                row.get("repo"),
                row.get("repositoryFullName"),
                row.get("slug"),
            ],
            source,
            policy,
            evidence,
        )
        _record_kind("project", _project_values(row), source, policy, evidence)
    # Explicit structured team/remit fields and prefixed labels apply even when
    # free-text contextual_evidence is disabled; only prose scanning stays gated.
    _record_kind(
        "remit",
        [row.get("remit"), row.get("workflow"), row.get("workflowId")],
        source,
        policy,
        evidence,
    )
    _record_kind(
        "team",
        [row.get("team"), row.get("teamId"), row.get("ownerTeam")],
        source,
        policy,
        evidence,
    )
    for label in _labels(row):
        for prefix, kind in (
            ("initiative:", "initiative"),
            ("program:", "initiative"),
            ("project:", "project"),
            ("repo:", "repository"),
            ("repository:", "repository"),
            ("team:", "team"),
            ("remit:", "remit"),
        ):
            if label.casefold().startswith(prefix):
                _record_kind(kind, label[len(prefix) :], source, policy, evidence)
    if "assignee" in policy.signals:
        _collect_assignees(row, source, policy, evidence)
    if "contextual_evidence" in policy.signals:
        _collect_context(row, policy, evidence, context_source)


def _flatten(value: object) -> list[object]:
    if isinstance(value, Mapping):
        if any(key in value for key in ("outbound", "inbound")):
            return [
                entry
                for key in ("outbound", "inbound")
                for entry in _flatten(value.get(key))
            ]
        # GitHub connections and Paperclip related-work collections both wrap
        # their rows in nodes/edges rather than returning a bare list.
        for key in ("nodes", "edges", "items"):
            if key in value:
                return _flatten(value[key])
        if "node" in value:
            return _flatten(value["node"])
        return [value]
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
        return [entry for item in value for entry in _flatten(item)]
    return [value] if value is not None else []


def _parent_ids(row: Mapping[str, Any]) -> list[str]:
    ids: set[str] = set()
    for key in PARENT_KEYS:
        for item in _flatten(row.get(key)):
            ids.update(_reference_ids(item))
    return sorted(ids)


def _reference_ids(value: object) -> set[str]:
    """Read identifiers from bare IDs and Paperclip's nested work references."""
    if isinstance(value, Mapping):
        ids: set[str] = set()
        for field in REFERENCE_FIELDS:
            ids.update(_first_id(value.get(field)))
        for field in NESTED_REFERENCE_FIELDS:
            if field in value:
                ids.update(_reference_ids(value[field]))
        # A relation row can have its own `id`; only use that fallback when
        # there is no explicit linked-issue identifier.
        if not ids:
            ids.update(_first_id(value.get("id")))
        return ids
    if isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
        return {item for entry in value for item in _reference_ids(entry)}
    return set(_first_id(value))


def _embedded_candidates(item: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    candidates = [item]
    candidates.extend(
        nested
        for key in NESTED_REFERENCE_FIELDS
        if isinstance((nested := item.get(key)), Mapping)
    )
    return candidates


def _expand_link_item(
    item: object, related: Mapping[str, Mapping[str, Any]]
) -> list[Mapping[str, Any]]:
    """Expand one linked item into all fetched and unresolved embedded rows."""
    if not isinstance(item, Mapping):
        return [
            related[identifier]
            for identifier in _first_id(item)
            if identifier in related
        ]
    expanded = [
        related[identifier]
        for identifier in sorted(_reference_ids(item))
        if identifier in related
    ]
    for candidate in _embedded_candidates(item):
        if not any(candidate.get(field) for field in EMBEDDED_EVIDENCE_FIELDS):
            continue
        candidate_ids = _reference_ids(candidate)
        if candidate_ids and any(identifier in related for identifier in candidate_ids):
            continue
        expanded.append(candidate)
    return expanded


def _linked_rows(
    issue: Mapping[str, Any], related: Mapping[str, Mapping[str, Any]]
) -> list[Mapping[str, Any]]:
    """Resolve every linked reference, preferring freshly fetched rows."""
    rows: list[Mapping[str, Any]] = []
    seen: set[int] = set()
    for key in LINKED_KEYS:
        for item in _flatten(issue.get(key)):
            for row in _expand_link_item(item, related):
                row_id = id(row)
                if row_id not in seen:
                    seen.add(row_id)
                    rows.append(row)
    return rows


def _related_rows(  # noqa: C901 -- linked and parent BFS graph traversal
    issue: Mapping[str, Any],
    related: Mapping[str, Mapping[str, Any]],
    signals: frozenset[str] = SIGNALS,
) -> tuple[list[tuple[Mapping[str, Any], bool]], bool]:
    """Return active linked/parent rows and whether the ancestor walk was cut off."""
    rows: list[tuple[Mapping[str, Any], bool]] = []
    positions: dict[int, int] = {}
    pending: list[tuple[str, int]] = []
    parent_seen: set[str] = set()
    truncated = False

    def add_row(row: Mapping[str, Any], is_parent: bool) -> None:
        key = id(row)
        if key in positions:
            index = positions[key]
            if is_parent and not rows[index][1]:
                rows[index] = (row, True)
            return
        positions[key] = len(rows)
        rows.append((row, is_parent))

    def enqueue(parent_id: str, depth: int) -> None:
        if parent_id not in parent_seen:
            parent_seen.add(parent_id)
            pending.append((parent_id, depth))

    if "parent_initiative" in signals:
        for parent_id in _parent_ids(issue):
            enqueue(parent_id, 0)
    if "linked_active_work" in signals:
        for row in _linked_rows(issue, related):
            # A closed link is not active evidence. Its ancestors do not become
            # evidence merely because the closed row names them as parents.
            if str(row.get("status") or "").casefold() in DONE_STATUSES:
                continue
            add_row(row, False)
            if "parent_initiative" in signals:
                for parent_id in _parent_ids(row):
                    enqueue(parent_id, 1)

    index = 0
    while index < len(pending):
        parent_id, depth = pending[index]
        index += 1
        parent_row = related.get(parent_id)
        if parent_row is None:
            continue
        add_row(parent_row, True)
        unseen = [a for a in _parent_ids(parent_row) if a not in parent_seen]
        if unseen and depth >= MAX_PARENT_DEPTH:
            truncated = True
            continue
        for ancestor in unseen:
            enqueue(ancestor, depth + 1)
    return rows, truncated


def _related_ids(
    issue: Mapping[str, Any], signals: frozenset[str] = SIGNALS
) -> set[str]:
    ids: set[str] = set()
    if "parent_initiative" in signals:
        ids.update(_parent_ids(issue))
    if "linked_active_work" in signals:
        for key in LINKED_KEYS:
            for item in _flatten(issue.get(key)):
                ids.update(_reference_ids(item))
    return ids
