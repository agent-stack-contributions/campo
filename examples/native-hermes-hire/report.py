"""Expose Paperclip's existing task helper as one report-only Hermes MCP tool."""

import json
import os
import subprocess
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
) -> dict[str, object]:
    """Report a result on your assigned issue. Use its short ID or UUID, without the title."""
    environment = {
        key: os.environ[key]
        for key in ("PATH", "PAPERCLIP_API_URL", "PAPERCLIP_BRIDGE_API_KEY")
    }
    environment["PAPERCLIP_RUN_ID"] = str(run_id)
    result = subprocess.run(  # noqa: S603 -- fixed helper argv and no shell
        [
            "/usr/local/bin/node",
            "/opt/native-hire/paperclip-task.mjs",
            "update-status",
            "--issue",
            issue,
            "--status",
            status,
            "--comment-file",
            "-",
        ],
        input=comment,
        text=True,
        capture_output=True,
        env=environment,
        timeout=20,
        check=False,
    )
    if result.returncode:
        raise ToolError(report_error(result.stdout))
    report = json.loads(result.stdout)
    if not isinstance(report, dict):
        raise RuntimeError("The Paperclip task helper returned an invalid report")
    return report


def report_error(output: str) -> str:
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
    if type(status) is int and 400 <= status < 600:
        return (
            f"Paperclip rejected the report (HTTP {status}). "
            "Check your assignment, current run ID and requested status."
        )
    return "The Paperclip task helper could not send the report."


if __name__ == "__main__":
    server.run()
