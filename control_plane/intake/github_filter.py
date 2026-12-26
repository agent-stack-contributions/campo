"""Decide, without a model, which GitHub issues agents may be given.

Every check fails closed. See docs/github-intake.md for the rules.
"""

from collections.abc import Set
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

# What is checked and what is passed on come from this one query. A page that
# reports more results makes the issue (or the whole listing) ineligible.
QUERY = """
query($owner: String!, $name: String!, $after: String) {
  repository(owner: $owner, name: $name) {
    issues(first: 50, after: $after, states: OPEN,
           orderBy: {field: CREATED_AT, direction: ASC}) {
      pageInfo { hasNextPage endCursor }
      nodes {
        number
        title
        body
        lastEditedAt
        author { __typename ... on User { databaseId } }
        labels(first: 100) { pageInfo { hasNextPage } nodes { name } }
        userContentEdits(first: 100) {
          pageInfo { hasNextPage }
          nodes { editedAt editor { __typename ... on User { databaseId } } }
        }
        timelineItems(first: 100, itemTypes: [LABELED_EVENT, RENAMED_TITLE_EVENT]) {
          pageInfo { hasNextPage }
          nodes {
            __typename
            ... on LabeledEvent {
              createdAt
              label { name }
              actor { __typename ... on User { databaseId } }
            }
            ... on RenamedTitleEvent {
              createdAt
              actor { __typename ... on User { databaseId } }
            }
          }
        }
      }
    }
  }
}
"""


@dataclass(frozen=True)
class Policy:
    maintainers: frozenset[int]
    label: str
    quiet: timedelta


@dataclass(frozen=True)
class Change:
    """One change to the title or body."""

    at: datetime
    by_maintainer: bool


class _Truncated(Exception):
    pass


def _nodes(connection: Any) -> list[Any]:
    if connection["pageInfo"]["hasNextPage"] is not False:
        raise _Truncated
    nodes = connection["nodes"]
    if not isinstance(nodes, list):
        raise TypeError("nodes")
    return nodes


def _time(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise ValueError("timestamp without a time zone")
    return parsed


def _is_maintainer(actor: Any, maintainers: Set[int]) -> bool:
    # A deleted account is null and a bot has no databaseId here: neither counts.
    return (
        isinstance(actor, dict)
        and actor.get("__typename") == "User"
        and actor.get("databaseId") in maintainers
    )


def refusal(issue: Any, policy: Policy) -> str | None:
    """Return why the issue must not become a task, or None when it may."""
    try:
        return _decide(issue, policy)
    except _Truncated:
        return "truncated_history"
    except (KeyError, TypeError, ValueError, AttributeError):
        return "missing_field"


def _body_edits(issue: Any, policy: Policy) -> list[Change]:
    edits = [
        Change(
            _time(edit["editedAt"]),
            _is_maintainer(edit["editor"], policy.maintainers),
        )
        for edit in _nodes(issue["userContentEdits"])
    ]
    if issue["lastEditedAt"] is not None:
        latest = _time(issue["lastEditedAt"])
        if not edits:
            raise KeyError("userContentEdits")
        # A latest edit that the history does not list has an unknown editor.
        if latest not in [edit.at for edit in edits]:
            edits.append(Change(latest, by_maintainer=False))
    return edits


def _decide(issue: Any, policy: Policy) -> str | None:
    number, title, body = issue["number"], issue["title"], issue["body"]
    if not (type(number) is int and isinstance(title, str) and isinstance(body, str)):
        return "missing_field"
    edits = _body_edits(issue, policy)
    events = _nodes(issue["timelineItems"])
    renames = [
        Change(
            _time(event["createdAt"]),
            _is_maintainer(event["actor"], policy.maintainers),
        )
        for event in events
        if event["__typename"] == "RenamedTitleEvent"
    ]
    labels = {label["name"].casefold() for label in _nodes(issue["labels"])}
    changes = edits + renames
    # "author" is null for a deleted account, but the key must be there.
    by_maintainer = _is_maintainer(issue["author"], policy.maintainers)
    if by_maintainer and all(change.by_maintainer for change in changes):
        return None
    if policy.label.casefold() not in labels:
        return "edited_by_non_maintainer" if by_maintainer else "not_approved"
    applied = [
        event
        for event in events
        if event["__typename"] == "LabeledEvent"
        and event["label"]["name"].casefold() == policy.label.casefold()
    ]
    if not applied:
        return "label_event_missing"
    approved = max(_time(event["createdAt"]) for event in applied)
    if not all(
        _is_maintainer(event["actor"], policy.maintainers)
        for event in applied
        if _time(event["createdAt"]) == approved
    ):
        return "label_not_by_maintainer"
    if any(change.at >= approved for change in changes):
        return "edited_after_approval"
    # A stranger can edit after the maintainer reads and before the label lands.
    # GitHub does not record what was read, so a recent stranger change refuses.
    if any(
        not change.by_maintainer and change.at > approved - policy.quiet
        for change in changes
    ):
        return "edited_shortly_before_approval"
    return None
