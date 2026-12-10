"""Expose Paperclip's existing task helper as one report-only Hermes MCP tool."""

import json
import os
import subprocess
import urllib.parse
import urllib.request
from typing import Literal
from uuid import UUID

from mcp.server.mcpserver import MCPServer  # type: ignore[import-not-found]
from mcp.server.mcpserver.exceptions import ToolError  # type: ignore[import-not-found]

server = MCPServer("Paperclip reporting", log_level="WARNING")


@server.tool()  # type: ignore[untyped-decorator]
def report_task(
    issue: str,
    status: Literal["done", "in_review", "blocked"],
    comment: str,
    run_id: UUID,
    unblock_action: str | None = None,
) -> dict[str, object]:
    """Report a result on your assigned issue. Use its short ID or UUID.

    For blocked work without a linked blocker or pending decision, use
    unblock_action to say what you need to do before you can resume.
    """
    if status == "blocked" and blockers_all_resolved(issue):
        # Paperclip wakes the assignee each time an issue enters blocked while
        # every linked blocker is already done. Reporting it again loops forever.
        return {
            "sent": False,
            "reason": (
                "Every linked blocker on this issue is already done or cancelled and "
                "no pending execution blocker/decision is open, so a blocked report "
                "would only wake you again. Nothing was sent. "
                "End this run, or report done or in_review if the work allows."
            ),
        }
    environment = {
        key: os.environ[key]
        for key in ("PATH", "PAPERCLIP_API_URL", "PAPERCLIP_BRIDGE_API_KEY")
    }
    environment["PAPERCLIP_RUN_ID"] = str(run_id)
    command = [
        "/usr/local/bin/node",
        "/opt/native-hire/task-helper/paperclip-task.mjs",
        "update-status",
        "--issue",
        issue,
        "--status",
        status,
        "--comment-file",
        "-",
    ]
    if unblock_action is not None:
        command.append(f"--unblock-action={unblock_action}")
    result = subprocess.run(  # noqa: S603 -- fixed helper argv and no shell
        command,
        input=comment,
        text=True,
        capture_output=True,
        env=environment,
        timeout=20,
        check=False,
    )
    if result.returncode:
        raise ToolError(report_error(result.stdout, status))
    report = json.loads(result.stdout)
    if not isinstance(report, dict):
        raise RuntimeError("The Paperclip task helper returned an invalid report")
    return report


def blockers_all_resolved(issue: str) -> bool:
    """True when the issue has linked blockers, none is open, and no decision blocks it.

    Paperclip schema contract (verified on pinned Paperclip `GET /api/issues/{id}`):
    - `blockedBy` is the list of linked blocker summaries, each with a `status`;
      `"done"` and `"cancelled"` are Paperclip's terminal statuses.
    - `executionBlocker` is non-null while a pending decision or execution gate is
      open; when present, a `blocked` report is still legitimate and must go through.
    - Trade-off: any HTTP/JSON read failure returns False (fail-open to sending) so
      transient API errors never drop legitimate blocked reports, at the cost of
      allowing the wake loop to return if Paperclip renames `blockedBy`. Re-test
      against a real Paperclip instance before changing these field names or statuses.
    """
    try:
        request = urllib.request.Request(  # noqa: S310 -- configured API URL
            f"{os.environ['PAPERCLIP_API_URL'].rstrip('/')}/api/issues/{urllib.parse.quote(issue, safe='')}",
            headers={
                "Authorization": f"Bearer {os.environ['PAPERCLIP_BRIDGE_API_KEY']}"
            },
        )
        with urllib.request.urlopen(request, timeout=5) as response:  # noqa: S310
            payload = json.load(response)
    except Exception:  # any failure falls back to sending
        return False
    if not isinstance(payload, dict) or payload.get("executionBlocker"):
        return False
    blockers = payload.get("blockedBy")
    if not isinstance(blockers, list) or not blockers:
        return False
    return all(
        isinstance(blocker, dict) and blocker.get("status") in ("done", "cancelled")
        for blocker in blockers
    )


def report_error(output: str, requested_status: str) -> str:
    # The native helper reports API failures as JSON on stdout. Forward the status
    # and a recovery hint without copying arbitrary server text into the tool result.
    try:
        failure = json.loads(output)
    except ValueError:
        failure = None
    status = failure.get("status") if isinstance(failure, dict) else None
    if status == 404:
        return (
            "Paperclip could not find this issue (HTTP 404). "
            "Use the issue ID or UUID from the assignment, without the title."
        )
    if status == 422 and requested_status == "blocked":
        return (
            "Paperclip rejected the blocked report (HTTP 422). "
            "Supply a next action unless there is already "
            "a linked blocker or pending decision."
        )
    if status == 422 and requested_status == "in_review":
        return (
            "Paperclip rejected the review report (HTTP 422). "
            "Set up a review in Paperclip before moving the issue to in_review."
        )
    if type(status) is int and 400 <= status < 600:
        return (
            f"Paperclip rejected the report (HTTP {status}). "
            "Check your assignment, current run ID and requested status."
        )
    return "The Paperclip task helper could not send the report."


if __name__ == "__main__":
    server.run()
