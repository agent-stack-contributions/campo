"""Recognise Campo's own delivery issues from the rows Paperclip really returns.

Paperclip drops `idempotencyKey` from issue list and read responses and
truncates long descriptions from the tail, so recognition uses the fixed
opening of each description Campo writes (`board.provide` and
`board.provide_requested`) and the tracker parent link.
"""

import re
from typing import Any

TRACKER_PREFIX = "Delivery tracker for pull request #"
REVIEW_TITLE_PREFIX = "Review PR #"
# Opening of every review task description Campo creates: pull request number,
# repository, full commit, then a known phrase. Anchored so an ordinary
# issue that merely quotes a phrase later in its text is never mistaken for a
# review task.
_OPENING = r"^Pull request #\d+ of `[^`]+` is at commit `[0-9a-f]{40}` and "
PRIMARY_REVIEW = re.compile(_OPENING + r"needs an independent review\b")
RECHECK = re.compile(_OPENING + r"needs another review\b")
REQUESTED_REVIEW = re.compile(_OPENING + r"already has an independent approval\b")


def is_tracker(row: dict[str, Any]) -> bool:
    """Whether an issue row is a delivery tracker Campo created (Paperclip drops idempotencyKey)."""
    return str(row.get("description") or "").startswith(TRACKER_PREFIX)


def is_primary_review(row: dict[str, Any]) -> bool:
    """Whether an issue row is the head's ordinary review task."""
    return bool(PRIMARY_REVIEW.match(str(row.get("description") or "")))


def is_requested_review(row: dict[str, Any]) -> bool:
    """Whether an issue row is the extra task for a still-requested reviewer."""
    return bool(REQUESTED_REVIEW.match(str(row.get("description") or "")))


def is_review_task(row: dict[str, Any]) -> bool:
    """Whether an issue row is any review task Campo created (including reminders)."""
    return (
        is_primary_review(row)
        or is_requested_review(row)
        or bool(RECHECK.match(str(row.get("description") or "")))
    )


def has_review_title(row: dict[str, Any]) -> bool:
    """Whether a tracker's child has the title Campo gives review tasks.

    Titles are easy to copy, so check the parent first.
    """
    return str(row.get("title") or "").startswith(REVIEW_TITLE_PREFIX)


PAUSE_PREFIX = "main-red@"


def is_pause(row: dict[str, Any], head: str = "") -> bool:
    """Whether a Paperclip issue is a red-main pause (for any head, or one head).

    Real Paperclip does not persist `idempotencyKey` on issue rows, so the
    reconciler stamps `campo:main-red@<head>` in the description and checks
    both fields.
    """
    key = f"{PAUSE_PREFIX}{head}"
    marker = f"campo:{key}"
    idem = str(row.get("idempotencyKey") or "")
    desc = str(row.get("description") or "")
    if head:
        return idem == key or marker in desc
    return idem.startswith(PAUSE_PREFIX) or f"campo:{PAUSE_PREFIX}" in desc
