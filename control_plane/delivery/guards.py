"""Last checks before a delivery write could interrupt a Paperclip turn."""

import sys
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime, timedelta
from typing import Any

from control_plane.clients.paperclip import Call
from control_plane.routing.limits import moment

# Most queued runs start within 30 seconds. Shorter windows risk interrupting
# newly starting runs during delivery writes; longer windows let a stuck queued
# run pin an issue. Test queue-grace deferral and expiry in
# `tests/test_delivery_guards.py` before changing this value.
QUEUE_GRACE = timedelta(seconds=30)
_count = ContextVar("delivery_deferrals", default=0)


@contextmanager
def report() -> Iterator[None]:
    """Keep counts local to one reconcile or merge pass, including failed passes."""
    token = _count.set(0)
    try:
        yield
    finally:
        print(f"delivery deferred_writes={_count.get()}", file=sys.stderr)
        _count.reset(token)


def defer(issue: dict[str, Any], action: str, reason: str) -> None:
    _count.set(_count.get() + 1)
    print(
        f"delivery deferred issue={issue['id']} action={action} reason={reason}",
        file=sys.stderr,
    )


def blocks(run: Any) -> bool:
    if not isinstance(run, dict):
        return True
    if run.get("status") in ("queued", "starting"):
        created = moment(run.get("createdAt"))
        return created is None or datetime.now(UTC) - created < QUEUE_GRACE
    return run.get("status") not in ("succeeded", "failed", "cancelled", "timed_out")


def is_busy(issue: dict[str, Any], busy: frozenset[str] | None = frozenset()) -> bool:
    active = issue.get("activeRun")
    return busy is None or str(issue["id"]) in busy or (bool(active) and blocks(active))


def idle(
    api: Call,
    issue: dict[str, Any],
    action: str,
    busy: frozenset[str] | None = frozenset(),
) -> bool:
    """The company snapshot can veto a write, never authorize one (50-row cap)."""
    if is_busy(issue, busy):
        defer(issue, action, "snapshot-busy-or-unknown")
        return False
    try:
        rows = api(f"/api/issues/{issue['id']}/live-runs")
    except (KeyError, RuntimeError, OSError, ValueError):
        rows = None
    if isinstance(rows, list) and not any(blocks(row) for row in rows):
        return True
    defer(issue, action, "live-or-unknown")
    return False


def busy_issues(api: Call, company_id: str) -> frozenset[str] | None:
    """Issue IDs with a `running` Paperclip execution, or `None` if unknown.

    Only running turns veto from this snapshot. Check the queue grace at
    write time, since a long pass can outlast it. Paperclip records
    the target issue across `issueId`, `nativeIssueId`, or
    `contextSnapshot.issueId` depending on wake source; verify Paperclip's
    `/live-runs` schema before changing those keys or status value. Returns
    `None` on errors, non-list responses, or non-dict rows so delivery defers
    instead of cancelling an in-flight turn.
    """
    try:
        rows = api(f"/api/companies/{company_id}/live-runs")
    except (KeyError, RuntimeError, OSError, ValueError):
        return None
    if not isinstance(rows, list):
        return None
    found: set[str] = set()
    for row in rows:
        if not isinstance(row, dict):
            return None
        if row.get("status") != "running":
            continue
        ctx = row.get("contextSnapshot")
        ctx_issue = ctx.get("issueId") if isinstance(ctx, dict) else None
        for candidate in (row.get("issueId"), row.get("nativeIssueId"), ctx_issue):
            if candidate:
                found.add(str(candidate))
    return frozenset(found)
