"""Private ownership gates for delivery tracking and policy backfill."""

import re
import sys
from collections.abc import Callable, Mapping
from typing import Any
from urllib.parse import quote

from control_plane import ownership as ownership_policy

Call = Callable[..., Any]
_SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


def _issue_path(raw_id: object) -> str | None:
    if not isinstance(raw_id, str):
        return None
    ident = raw_id.strip()
    if not ident or ".." in ident or not _SAFE_ID.fullmatch(ident):
        return None
    return f"/api/issues/{quote(ident, safe='')}"


def read_for_backfill(
    api: Call, target: Any, row: Mapping[str, Any], path: str
) -> dict[str, Any] | None:
    """Read the full issue and verify ownership before a backfill policy write.

    Returns the fetched issue when backfill may proceed, or None to skip privately.
    """
    ownership = getattr(target, "ownership", None)
    if not ownership:
        fetched = api(path)
        return fetched if isinstance(fetched, dict) else None
    safe_path = _issue_path(row.get("id")) or path
    try:
        current = api(safe_path)
        if not isinstance(current, dict):
            raise ValueError("Paperclip issue read did not return an object")
    except Exception:
        print(
            f"ownership:backfill:{row.get('id', 'unknown')} "
            "status=uncertain ownership_evidence_unavailable",
            file=sys.stderr,
        )
        return None
    decision = ownership_policy.check(
        api,
        ownership,
        current,
        str(ownership.get("team") or ""),
        repository=getattr(target, "slug", ""),
    )
    if decision.status != ownership_policy.ALLOW:
        print(
            f"ownership:backfill:{row.get('id', 'unknown')} " + decision.private(),
            file=sys.stderr,
        )
        return None
    return current


def pull_action(
    paperclip: Call,
    target: Any,
    pull: Mapping[str, Any],
    find_tracker: Callable[..., Any],
) -> str | None:
    """Check a pull request and its existing tracker before any delivery write."""
    if not target.ownership:
        return None
    tracker_unavailable = False
    full_where: dict[str, Any] | None = None
    try:
        where = find_tracker(
            paperclip, target.company_id, target.project_id, target.slug, pull["number"]
        )
    except Exception:
        # An unreadable tracker is not permission to delegate. Preserve the
        # failure as missing ownership evidence instead of allowing an owned
        # pull to bypass the follow-up task's exclusion history.
        tracker_unavailable = True
        where = None
    if where is not None:
        # Issue-list rows omit relatedWork in Paperclip. Re-read the tracker so
        # follow-up and cross-team linked-work evidence reaches the check.
        safe_path = _issue_path(where.get("id"))
        if safe_path is None:
            tracker_unavailable = True
        else:
            try:
                fetched = paperclip(safe_path)
                if not isinstance(fetched, dict):
                    raise ValueError("Paperclip tracker read did not return an object")
                full_where = fetched
            except Exception:
                tracker_unavailable = True
    # Check pull and tracker separately, allowing only if neither objects:
    # merging would let an empty tracker `labels: []` hide a pull label.
    contexts = [dict(pull), *([full_where] if full_where is not None else [])]
    decisions = [
        ownership_policy.check(
            paperclip,
            target.ownership,
            context,
            str(target.ownership.get("team") or ""),
            repository=target.slug,
        )
        for context in contexts
    ]
    decision = next(
        (item for item in decisions if item.status != ownership_policy.ALLOW),
        decisions[0],
    )
    if tracker_unavailable and decision.status == ownership_policy.ALLOW:
        decision = ownership_policy.Decision(
            ownership_policy.UNCERTAIN,
            decision.team,
            tuple(dict.fromkeys((*decision.reasons, "ownership_evidence_unavailable"))),
            tuple(dict.fromkeys((*decision.evidence, "tracker"))),
        )
    if decision.status == ownership_policy.ALLOW:
        return None
    print(
        f"ownership:delivery:{pull.get('number', 'unknown')} {decision.private()}",
        file=sys.stderr,
    )
    reasons = ",".join(decision.reasons) or decision.status
    return f"ownership:{decision.status}:{reasons}"
