"""Which tickets of the ready queue can be taken, and in what order."""

from collections.abc import Mapping
from typing import Any

# Paperclip's priorities, most urgent first. An unknown value sorts last.
PRIORITIES = ("critical", "high", "medium", "low")


def blockers(issue: Mapping[str, Any]) -> list[str]:
    """The issues this one still depends on. As in Paperclip, only `done` clears one."""
    return [
        str(row.get("identifier") or row.get("id"))
        for row in issue.get("blockedBy") or []
        if row.get("status") != "done"
    ]


def urgency(issue: Mapping[str, Any]) -> tuple[int, str]:
    """Queue order: priority first, then the oldest ticket."""
    priority = issue.get("priority") or "medium"
    rank = PRIORITIES.index(priority) if priority in PRIORITIES else len(PRIORITIES)
    return rank, str(issue.get("createdAt"))
