"""Read reviewer observations from the review task, never the external provider."""

import json
import re
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from functools import cached_property
from typing import Any
from urllib.parse import quote, urlsplit

from control_plane.delivery.evidence_forgejo import NO, UNKNOWN, YES

# Grants can change. Limit reuse to a day and require prompt posting so a
# reviewer cannot accidentally refresh an old observation by reposting it.
MAX_AGE = timedelta(hours=24)
Record = dict[str, Any]


def valid_reference(ref: str) -> bool:
    target, _, revision = ref.rpartition("@")
    if not re.fullmatch(r"[a-fA-F0-9]{40}(?:[a-fA-F0-9]{24})?", revision):
        return False
    if not re.fullmatch(r"external:[\w.-]+:[^\s`|?#\\\x00-\x1f]+", target):
        return False
    resource = target.split(":", 2)[2]
    try:
        # Missing slashes can make urlsplit treat user info as a path.
        first = (
            re.sub(r"^[a-zA-Z][a-zA-Z0-9+.-]*:", "", resource)
            .lstrip("/")
            .split("/", 1)[0]
        )
        return "@" not in first and urlsplit(resource).username is None
    except ValueError:
        return False


def _timestamp(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        stamp = datetime.fromisoformat(value)
        return stamp.astimezone(UTC) if stamp.tzinfo else None
    except (ValueError, OverflowError):
        return None


def _unique(pairs: list[tuple[str, Any]]) -> Record:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate key")
    return result


def _reject_constant(value: str) -> None:
    raise ValueError("non-JSON number")


def _parse(body: Any) -> Record:
    if not isinstance(body, str):
        return {}
    body = body.strip()
    fence = re.fullmatch(r"```json\r?\n(.*)\r?\n```", body, re.DOTALL)
    try:
        result = json.loads(
            fence[1] if fence else body,
            object_pairs_hook=_unique,
            parse_constant=_reject_constant,
        )
    except (ValueError, RecursionError):
        return {}
    return result if isinstance(result, dict) else {}


def _now() -> datetime:
    return datetime.now(UTC)


def _verdict(result: Record, created: datetime, reviewer: str) -> tuple[str, str]:
    version = result.get("version")
    if type(version) is not int or version != 1:
        return UNKNOWN, "unsupported external result version"
    if result.get("reviewer_agent_id") != reviewer:
        return UNKNOWN, "reviewer identity mismatch"
    verdict = result.get("verdict")
    if verdict not in (YES, NO, UNKNOWN):
        return UNKNOWN, "invalid access verdict"
    observed = _timestamp(result.get("observed_at"))
    now = _now()
    if not observed or observed > now:
        return UNKNOWN, "missing, invalid or future observation time"
    if now - observed > MAX_AGE:
        return UNKNOWN, f"stale observation; last answer was {verdict}"
    # Allow 5 minutes of reviewer clock skew (while `observed > now` stays
    # rejected above) so slight drift does not turn a fresh check into unknown.
    # Cap posting lag at 1 hour so a reviewer cannot refresh an older check by
    # reposting it later. Tightening either bound rejects legitimate checks;
    # loosening the 1-hour cap weakens repost protection.
    if not -timedelta(minutes=5) <= created - observed <= timedelta(hours=1):
        return UNKNOWN, "observation time too far from comment time"
    return str(verdict), "reviewer observation on the review task"


class ExternalResults:
    """One lazy snapshot per report, shared by all external rows."""

    def __init__(self, get: Callable[[str], Any], task: str, reviewer: str) -> None:
        self.get = get
        self.task = task
        self.reviewer = reviewer
        self.path = f"/api/issues/{quote(task, safe='')}"

    @cached_property
    def comments(self) -> list[tuple[Record, Record]] | None:
        comments = self.get(f"{self.path}/comments")
        if not isinstance(comments, list):
            return None
        return [
            (c, _parse(c.get("body")))
            for c in comments
            if isinstance(c, dict)
            and c.get("issueId") == self.task
            and c.get("authorAgentId") == self.reviewer
        ]

    @cached_property
    def runs(self) -> set[str]:
        runs = self.get(f"{self.path}/runs")
        if not isinstance(runs, list):
            return set()
        return {
            r["runId"]
            for r in runs
            if isinstance(r, dict)
            and r.get("agentId") == self.reviewer
            and isinstance(r.get("runId"), str)
        }

    def _attributed(self, comment: Record) -> bool:
        # Require raw agent/run IDs and `origin == "comment"` so system notes,
        # fast responses, and derived attribution fields cannot spoof a reviewer
        # verdict. Edit detection relies on Paperclip keeping `createdAt` equal
        # to `updatedAt` until a comment is edited or deleted; retest these
        # fields and `/comments` soft-delete retention after Paperclip upgrades.
        run = comment.get("createdByRunId")
        return (
            comment.get("authorType") == "agent"
            and comment.get("authorUserId") in (None, "")
            and comment.get("origin") == "comment"
            and comment.get("deletedAt") in (None, "")
            and comment.get("updatedAt") == comment.get("createdAt")
            and isinstance(run, str)
            and bool(run.strip())
            and run in self.runs
        )

    def access(self, ref: str) -> tuple[str, str]:
        if self.comments is None:
            return UNKNOWN, "could not read review comments"
        target, _, revision = ref.rpartition("@")
        _, provider, resource = target.split(":", 2)
        # Select before validating: a newer invalid result retires an older yes.
        matches = [
            (c, r)
            for c, r in self.comments
            # Paperclip clears deleted bodies, and an edit can alter or clear a
            # newer comment's reference, so treat either as matching to retire
            # older `yes` results to `unknown`.
            if (
                c.get("deletedAt") not in (None, "")
                or c.get("updatedAt") != c.get("createdAt")
                or (
                    r.get("provider") == provider
                    and r.get("resource") == resource
                    and r.get("source_revision") == revision
                )
            )
        ]
        if not matches:
            return UNKNOWN, "no reviewer result for this resource and revision"
        dated = [(_timestamp(c.get("createdAt")), c, r) for c, r in matches]
        newest = max((stamp for stamp, _, _ in dated if stamp), default=None)
        latest = [(c, r) for stamp, c, r in dated if stamp == newest or stamp is None]
        if newest is None or len(latest) != 1:
            return UNKNOWN, "cannot determine newest reviewer result"
        comment, result = latest[0]
        if not self._attributed(comment):
            return UNKNOWN, "edited, deleted or unverified reviewer comment or run"
        return _verdict(result, newest, self.reviewer)
