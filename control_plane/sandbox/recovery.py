"""Show interrupted Paperclip work that still needs a decision from the owner."""

import re
import sys
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from pathlib import Path
from typing import Any
from urllib.parse import quote

from control_plane.delivery.board import list_issues
from control_plane.sandbox.services import Api, sign_in_paperclip

# Paperclip issue-recovery API contract (pinned reporting-line server,
# routes/issues.js and services/issue-recovery-actions.js):
# - GET /api/companies/{id}/issues includes `activeRecoveryAction` (fallback:
#   GET /api/issues/{id}/recovery-actions -> `active`).
# - Holds needing an owner decision have `cause == CAUSE`, status `active` or
#   `escalated`, and `evidence.runId` (fallback: GET /api/issues/{id} ->
#   `executionBlocker.runId`).
# - A hold can also show only as `executionBlocker` on GET /api/issues/{id},
#   with no `activeRecoveryAction`. The issue list may omit that field or
#   serialize it as null, so open (non-terminal) issues without a list-carried
#   blocker are read one by one. A non-null `executionBlocker` on an open
#   issue is listed with assignee and reason.
# - Board link format is `/{company.issuePrefix}/issues/{issue.identifier}`.
CAUSE = "legacy_execution_requires_reconciliation"
TERMINAL = ("done", "cancelled")

# Single-issue reads can take about half a second each. A bounded pool keeps
# reports with several hundred open tasks below the 20-second guest limit
# without sending an unbounded burst of requests to Paperclip.
# Lower values can exceed the 20-second timeout in instance.py, and status then
# prints "unavailable or incomplete". Higher values put more simultaneous load
# on Paperclip. Before changing it, time `campo sandbox status` with several
# hundred open tasks.
MAX_CONCURRENT_READS = 32


def rows(payload: object) -> list[dict[str, Any]]:
    if not isinstance(payload, list) or not all(
        isinstance(row, dict) for row in payload
    ):
        raise ValueError("Paperclip did not return a list of records.")
    return payload


def token(value: object) -> str:
    # Only show identifiers, not free-form run errors or other evidence that
    # might contain private text or terminal control characters.
    return (
        value
        if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_-]+", value)
        else ""
    )


def pending(api: Api, board: str) -> Iterator[str]:
    for company in rows(api.call("/api/companies")):
        company_id = quote(company["id"], safe="")
        # Paperclip caps one issue-list response at 100 rows, so a single call
        # would silently omit holds on later pages. Follow every offset page.
        issues = list_issues(api.call, company_id, {})
        with ThreadPoolExecutor(
            max_workers=min(MAX_CONCURRENT_READS, len(issues)) or 1
        ) as pool:
            lines = pool.map(partial(decision, api, board, company), issues)
            for line in lines:
                if line:
                    yield line


def route(company: dict[str, Any], issue: dict[str, Any], issue_id: str) -> str:
    identifier = token(issue.get("identifier"))
    prefix = token(company.get("issuePrefix")) or identifier.rpartition("-")[0]
    # Match the Paperclip board's company-prefixed issue route, not the API URL.
    return (
        f"/{prefix}/issues/{identifier}"
        if prefix and identifier
        else f"/issues/{issue_id}"
    )


def blocker_line(
    api: Api, board: str, company: dict[str, Any], issue: dict[str, Any], path: str
) -> str | None:
    if issue.get("status") in TERMINAL:
        return None
    if (
        issue.get("status") is not None
        and isinstance(issue.get("executionBlocker"), dict)
        and issue["executionBlocker"]
    ):
        # List status is present and non-terminal and the list already
        # carries a blocker, so no single-issue read is needed.
        blocker = issue["executionBlocker"]
        detail: dict[str, Any] = {}
    else:
        # The list omits status, or carries no (non-empty) blocker --
        # including an explicit null -- so fetch the detail: a
        # done/cancelled task is not open, even if held, and a hold
        # may exist only on the detail.
        detail = api.object(path)
        if detail.get("status") in TERMINAL:
            return None
        blocker = detail.get("executionBlocker", issue.get("executionBlocker"))
    if not isinstance(blocker, dict) or not blocker:
        return None
    issue_id = quote(issue["id"], safe="")
    identifier = token(issue.get("identifier")) or token(detail.get("identifier"))
    assignee = (
        token(issue.get("assigneeAgentId"))
        or token(detail.get("assigneeAgentId"))
        or token(issue.get("assigneeUserId"))
        or token(detail.get("assigneeUserId"))
        or "unassigned"
    )
    reason = "not recorded"
    for key in ("cause", "reason", "kind", "type"):
        if token(blocker.get(key)):
            reason = token(blocker.get(key))
            break
    run = token(blocker.get("runId"))
    line = f"{identifier or issue_id} | assignee {assignee} | {reason}"
    if run:
        line += f" | run {run}"
    return f"{line} | {board}{route(company, {**issue, **detail}, issue_id)}"


def decision(
    api: Api, board: str, company: dict[str, Any], issue: dict[str, Any]
) -> str | None:
    issue_id = quote(issue["id"], safe="")
    path = f"/api/issues/{issue_id}"
    # Use the current action, not the action history or the run's status alone:
    # an interrupted run may already be resolved or safe for Paperclip to retry.
    if "activeRecoveryAction" in issue:
        action = issue["activeRecoveryAction"]
    else:
        action = api.object(f"{path}/recovery-actions")["active"]
    if (
        action is not None
        and not action.get("executionBlockerOnly")
        and action["cause"] == CAUSE
        and action["status"]
        in (
            "active",
            "escalated",
        )
    ):
        evidence = action["evidence"]
        run = token(evidence.get("runId"))
        if not run:
            blocker = api.object(path).get("executionBlocker") or {}
            run = token(blocker.get("runId")) if blocker.get("cause") == CAUSE else ""
        identifier = token(issue.get("identifier"))
        return f"{identifier or issue_id} | run {run or 'not recorded'} | {board}{route(company, issue, issue_id)}"
    # No qualifying recovery action: the hold may still be an executionBlocker.
    return blocker_line(api, board, company, issue, path)


def report(port: int, board: str, email: str, password_file: Path) -> None:
    print("Work waiting for your decision:", flush=True)
    api = Api(f"http://127.0.0.1:{port}")
    sign_in_paperclip(api, email, password_file.read_text().strip())
    found = False
    for line in pending(api, board):
        print(f"  {line}", flush=True)
        found = True
    if not found:
        print("  No interrupted work needs a decision.")


def main() -> None:
    from control_plane.sandbox.install import EMAIL, PRIVATE

    try:
        report(int(sys.argv[1]), sys.argv[2], EMAIL, PRIVATE / "paperclip-password")
    except (OSError, RuntimeError, ValueError, KeyError, TypeError, AttributeError):
        # Do not print response bodies, credentials, or raw evidence on failure.
        sys.exit("Could not read the interrupted work from Paperclip.")


if __name__ == "__main__":
    main()
