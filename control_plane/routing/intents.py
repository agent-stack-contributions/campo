"""Durable intents for the router's separate assignee and comment writes.

An intent is a comment containing only ``campo:routing-intent`` metadata. It
records the exact target and previous agent IDs before the assignee PATCH. A
final ``campo:routing`` marker with the same sequence supersedes the intent.
This lets a later pass distinguish an unconfirmed PATCH from a completed
assignment without posting another intent. Paperclip activity supplies the extra
evidence needed before an unresolved intent can be retried.
"""

import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

Call = Callable[..., Any]

INTENT = re.compile(
    r"<!-- campo:routing-intent:([^:\s]+):(\d+):([a-z0-9-]+):([a-z0-9-]+) -->"
)
ABORT = re.compile(r"<!-- campo:routing-abort:([^:\s]+):(\d+):([a-z0-9-]+) -->")


@dataclass(frozen=True)
class Intent:
    """One recorded routing intent, keyed by its issue and sequence."""

    ident: str
    seq: int
    target: str
    previous: str
    created_at: str


def marker(ident: str, seq: int, target: str, previous: str) -> str:
    """Return the metadata marker for an intent; an empty previous owner is `-`."""
    return f"campo:routing-intent:{ident}:{seq}:{target}:{previous or '-'}"


def abort_marker(ident: str, seq: int, target: str) -> str:
    """Return a marker cancelling an intent whose PATCH did not land."""
    return f"campo:routing-abort:{ident}:{seq}:{target}"


def parse(comments: list[dict[str, Any]]) -> list[Intent]:
    """Read intent markers from comments, oldest first."""
    found: list[Intent] = []
    for row in sorted(comments, key=lambda c: str(c.get("createdAt"))):
        match = INTENT.search(str(row.get("body") or ""))
        if match is None:
            continue
        found.append(
            Intent(
                ident=match[1],
                seq=int(match[2]),
                target=match[3],
                previous="" if match[4] == "-" else match[4],
                created_at=str(row.get("createdAt") or ""),
            )
        )
    return found


def pending(
    comments: list[dict[str, Any]],
    marks: list[tuple[str, int, str]],
    ident: str,
) -> Intent | None:
    """Return the latest intent only when no final marker supersedes it."""
    aborted = set()
    for row in comments:
        match = ABORT.search(str(row.get("body") or ""))
        if match is not None:
            aborted.add((match[1], int(match[2]), match[3]))
    candidates = [item for item in parse(comments) if item.ident == ident]
    if not candidates:
        return None
    # A newer abort or final marker supersedes older intents; never resurrect an
    # older operation just because the newest one was cancelled.
    latest = max(candidates, key=lambda item: item.seq)
    if (latest.ident, latest.seq, latest.target) in aborted:
        return None
    final_seq = max((seq for _, seq, _ in marks), default=0)
    if final_seq >= latest.seq:
        return None
    return latest


# The activity log is the additional evidence needed when the current owner is
# the recorded previous owner (or is empty).  A current owner alone cannot
# distinguish a failed PATCH from a later human restoration.
UNAPPLIED = "unapplied"
APPLIED = "applied"
CHANGED = "changed"
UNKNOWN = "unknown"
_UNCERTAIN_CHANGE = ("<uncertain>", "<uncertain>")


def _updated_assignment_change(details: Mapping[str, Any]) -> tuple[str, str] | None:
    """Extract an assignment transition from ``issue.updated`` details."""
    changes = details.get("changes")
    previous = details.get("_previous")
    if isinstance(changes, Mapping):
        if "assigneeUserId" in changes:
            return _UNCERTAIN_CHANGE
        if "assigneeAgentId" in changes:
            change = changes["assigneeAgentId"]
            if not isinstance(change, Mapping):
                return _UNCERTAIN_CHANGE
            return str(change.get("from") or ""), str(change.get("to") or "")
    if details.get("assigneeUserId") is not None:
        return _UNCERTAIN_CHANGE
    if isinstance(previous, Mapping) and (
        "assigneeUserId" in previous or "assigneeAgentId" in previous
    ):
        return _UNCERTAIN_CHANGE
    if "assigneeAgentId" in details:
        change = details["assigneeAgentId"]
        if isinstance(change, Mapping):
            return str(change.get("from") or ""), str(change.get("to") or "")
        return _UNCERTAIN_CHANGE
    return None


def _assignment_change(row: Mapping[str, Any]) -> tuple[str, str] | None:
    """Read an assignment decision from a Paperclip issue activity row.

    Release and checkout rows do not carry an ``assigneeAgentId`` change, but
    they still represent a person's assignment decision.  A sentinel pair keeps
    them in the evidence window without mistaking them for the router's PATCH.
    Unexpected ``assigneeAgentId`` shapes or any ``assigneeUserId`` change fail
    closed as ``_UNCERTAIN_CHANGE`` so recovery never treats them as unapplied.
    """
    action = row.get("action")
    if action in {"issue.released", "issue.checked_out"}:
        return (str(action), str(action))
    if action != "issue.updated":
        return None
    details = row.get("details")
    if not isinstance(details, Mapping):
        return None
    return _updated_assignment_change(details)


def _ordered_activity(activity: list[Any]) -> list[Mapping[str, Any]]:
    """Return activity newest first, including doubles without timestamps."""
    rows = [row for row in activity if isinstance(row, Mapping)]
    if rows and all(row.get("createdAt") for row in rows):
        return sorted(rows, key=lambda row: str(row["createdAt"]), reverse=True)
    return rows


def _intent_activity(
    activity: list[Mapping[str, Any]], comments: list[dict[str, Any]], intent: Intent
) -> int | None:
    """Locate the comment activity that opens the intent's history window."""
    wanted = marker(intent.ident, intent.seq, intent.target, intent.previous)
    intent_rows = [row for row in comments if wanted in str(row.get("body") or "")]
    comment_ids = {str(row["id"]) for row in intent_rows if row.get("id")}
    for index, row in enumerate(activity):
        if row.get("action") != "issue.comment_added":
            continue
        details = row.get("details")
        details = details if isinstance(details, Mapping) else {}
        comment_id = details.get("commentId")
        snippet = str(details.get("bodySnippet") or "")
        if (comment_id and str(comment_id) in comment_ids) or wanted in snippet:
            return index
        # Test and older API doubles may not expose comment IDs.  The timestamp
        # is sufficient only when the comment itself has no ID to disambiguate.
        if (
            not comment_ids
            and intent.created_at
            and row.get("createdAt") == intent.created_at
        ):
            return index
    return None


def patch_evidence(
    api: Call,
    issue: Mapping[str, Any],
    intent: Intent,
    comments: list[dict[str, Any]],
) -> str:
    """Classify what activity proves about an unresolved assignee PATCH.

    ``UNAPPLIED`` requires both a matching intent-comment activity row and no
    assignee transition after that row.  Thus a missing or truncated activity
    response is ``UNKNOWN``, never permission to overwrite a restored owner.
    Any transition involving the target means that a landing (and possibly a
    later restoration) must be preserved rather than retried.  Release and
    checkout rows are assignment decisions too, even though they use different
    detail fields from an assignee PATCH.
    """
    try:
        activity = api(f"/api/issues/{issue['id']}/activity")
    except Exception:
        return UNKNOWN
    if not isinstance(activity, list):
        return UNKNOWN
    ordered = _ordered_activity(activity)
    at = _intent_activity(ordered, comments, intent)
    if at is None:
        return UNKNOWN
    changes = [
        change
        for row in ordered[:at]
        if (change := _assignment_change(row)) is not None
    ]
    if _UNCERTAIN_CHANGE in changes:
        return UNKNOWN
    current = str(issue.get("assigneeAgentId") or "")
    if current == intent.target:
        # Only the first transition to the target can be the intent's PATCH.
        # Later transitions away and back are a person's subsequent choice.
        chronological = list(reversed(changes))
        if (
            len(chronological) == 1
            and chronological[0][0] in {intent.previous, ""}
            and chronological[0][1] == intent.target
        ):
            return APPLIED
        return CHANGED if changes else UNKNOWN
    if any(intent.target in change for change in changes):
        return APPLIED
    if changes:
        return CHANGED
    if current != intent.previous:
        return UNKNOWN
    return UNAPPLIED


def uncertain_marker(ident: str, seq: int, target: str) -> str:
    """Metadata for a visible, once-per-intent uncertain-recovery report."""
    return f"campo:routing-recovery-uncertain:{ident}:{seq}:{target}"


def uncertain_note(pool: str, selected: str) -> str:
    """Explain why no automatic assignment was made during uncertain recovery."""
    return (
        f"Pool {pool}: routing recovery is uncertain for {selected}; issue activity "
        "did not prove whether the assignee PATCH landed. No assignment was changed; "
        "manual reconciliation is required."
    )


def next_seq(comments: list[dict[str, Any]], marks: list[tuple[str, int, str]]) -> int:
    """Allocate a sequence above both final markers and recorded intents."""
    sequences = [seq for _, seq, _ in marks]
    sequences.extend(item.seq for item in parse(comments))
    return max(sequences, default=0) + 1


def intent_note(pool: str, selected: str, previous: str) -> str:
    """Human-readable text for the durable pre-PATCH intent comment."""
    return (
        f"Pool {pool}: recording routing intent for {selected}; "
        f"previous assignee: {previous or 'none'}."
    )


def recovered_note(pool: str, selected: str) -> str:
    """Final comment used when only the original PATCH needs confirmation."""
    return f"Pool {pool}: recovered routing intent for {selected}."


def _comment(api: Call, issue: str, body: str, marker: str) -> None:
    api(f"/api/issues/{issue}/comments", {"body": f"{body}\n\n<!-- {marker} -->"})


def _has(comments: list[dict[str, Any]], marker: str) -> dict[str, Any] | None:
    for row in comments:
        if f"<!-- {marker} -->" in str(row.get("body") or ""):
            return row
    return None


def write_intent(  # noqa: PLR0913 -- one ticket's durable write inputs
    api: Call,
    issue: Mapping[str, Any],
    pool: str,
    ident: str,
    seq: int,
    chosen: str,
    selected: str,
    previous: str,
) -> None:
    """Write an intent, continuing only if a lost response actually stored it."""
    intent_marker = marker(ident, seq, chosen, previous)
    try:
        _comment(
            api, str(issue["id"]), intent_note(pool, selected, previous), intent_marker
        )
    except Exception as error:
        try:
            stored = api(f"/api/issues/{issue['id']}/comments") or []
        except Exception:
            raise error from None
        if _has(stored, intent_marker) is None:
            raise error from None


def reconcile_patch_failure(  # noqa: PLR0913 -- one ticket's recovery inputs
    api: Call,
    issue: Mapping[str, Any],
    pool: str,
    ident: str,
    chosen: str,
    selected: str,
    seq: int,
    previous: str = "",
) -> None:
    """Confirm a stored PATCH or cancel its intent after an ambiguous error.

    A fresh owner read alone is not enough to abort: activity must also show
    that no assignee transition followed the intent. Otherwise a stale read can
    cancel a PATCH that actually landed.
    """
    try:
        fresh = api(f"/api/issues/{issue['id']}") or {}
        if not isinstance(fresh, Mapping) or not fresh:
            return
        comments = api(f"/api/issues/{issue['id']}/comments") or []
        intent_marker = marker(ident, seq, chosen, previous)
        created_at = next(
            (
                str(row.get("createdAt") or "")
                for row in comments
                if intent_marker in str(row.get("body") or "")
            ),
            "",
        )
        intent = Intent(ident, seq, chosen, previous, created_at)
        if str(fresh.get("assigneeAgentId") or "") == chosen:
            if patch_evidence(api, fresh, intent, comments) != APPLIED:
                return
            final = f"campo:routing:{ident}:{selected}:{seq}"
            if _has(comments, final) is None:
                _comment(
                    api,
                    str(issue["id"]),
                    recovered_note(pool, selected),
                    final,
                )
            return
        if patch_evidence(api, fresh, intent, comments) != UNAPPLIED:
            return
        abort = abort_marker(ident, seq, chosen)
        if _has(comments, abort) is None:
            _comment(
                api,
                str(issue["id"]),
                f"Pool {pool}: routing intent abandoned; "
                "assignee PATCH was not confirmed.",
                abort,
            )
    except Exception:
        # Preserve the original PATCH error. The next pass can retry this
        # reconciliation if either read or the confirmation write failed.
        return


def patch_assignment(  # noqa: PLR0913 -- one ticket's assignment inputs
    api: Call,
    issue: Mapping[str, Any],
    pool: str,
    ident: str,
    chosen: str,
    selected: str,
    seq: int,
) -> None:
    """PATCH once and reconcile an ambiguous failure without retrying it."""
    # Capture before the PATCH so an in-place mutation of `issue` cannot corrupt
    # the recorded previous owner used to locate the intent comment.
    previous = str(issue.get("assigneeAgentId") or "")
    try:
        api(f"/api/issues/{issue['id']}", {"assigneeAgentId": chosen}, "PATCH")
    except Exception:
        reconcile_patch_failure(
            api,
            issue,
            pool,
            ident,
            chosen,
            selected,
            seq,
            previous=previous,
        )
        raise
