"""Show interrupted Paperclip work that still needs a decision from the owner."""

import re
import sys
from collections.abc import Iterator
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
# - Board link format is `/{company.issuePrefix}/issues/{issue.identifier}`.
CAUSE = "legacy_execution_requires_reconciliation"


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
        for issue in list_issues(api.call, company_id, {}):
            line = decision(api, board, company, issue)
            if line:
                yield line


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
    if action is None or action["cause"] != CAUSE:
        return None
    if action["status"] not in ("active", "escalated"):
        return None
    evidence = action["evidence"]
    run = token(evidence.get("runId"))
    if not run:
        blocker = api.object(path).get("executionBlocker") or {}
        run = token(blocker.get("runId")) if blocker.get("cause") == CAUSE else ""
    identifier = token(issue.get("identifier"))
    prefix = token(company.get("issuePrefix")) or identifier.rpartition("-")[0]
    # Match the Paperclip board's company-prefixed issue route, not the API URL.
    route = (
        f"/{prefix}/issues/{identifier}"
        if prefix and identifier
        else f"/issues/{issue_id}"
    )
    return f"{identifier or issue_id} | run {run or 'not recorded'} | {board}{route}"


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
