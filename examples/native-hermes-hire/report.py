"""Expose Paperclip's existing task helper as one report-only Hermes MCP tool."""

import json
import os
import subprocess
from typing import Literal
from uuid import UUID

from mcp.server.mcpserver import MCPServer  # type: ignore[import-not-found]

server = MCPServer("Paperclip reporting", log_level="WARNING")


@server.tool()  # type: ignore[untyped-decorator]
def report_task(
    issue: str,
    status: Literal["done", "in_review", "blocked"],
    comment: str,
    run_id: UUID,
) -> dict[str, object]:
    """Report the disposition and result of a Paperclip issue assigned to this agent."""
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
        raise RuntimeError("Paperclip rejected the task report")
    report = json.loads(result.stdout)
    if not isinstance(report, dict):
        raise RuntimeError("The Paperclip task helper returned an invalid report")
    return report


if __name__ == "__main__":
    server.run()
