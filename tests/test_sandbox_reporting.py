"""Check the feedback Hermes gets after a rejected Paperclip report."""

import json
import runpy
import subprocess
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from uuid import UUID

import pytest

REPORT_TOOL = (
    Path(__file__).resolve().parents[1] / "examples/native-hermes-hire/report.py"
)


class ToolError(Exception):
    """Stand in for the MCP SDK's tool execution error."""


@pytest.fixture
def report_tool(monkeypatch):
    mcpserver = ModuleType("mcp.server.mcpserver")
    monkeypatch.setattr(
        mcpserver,
        "MCPServer",
        lambda *_a, **_k: SimpleNamespace(tool=lambda: lambda fn: fn),
        raising=False,
    )
    monkeypatch.setitem(sys.modules, "mcp.server.mcpserver", mcpserver)
    exceptions = ModuleType("mcp.server.mcpserver.exceptions")
    monkeypatch.setattr(exceptions, "ToolError", ToolError, raising=False)
    monkeypatch.setitem(sys.modules, exceptions.__name__, exceptions)
    monkeypatch.setenv("PAPERCLIP_API_URL", "http://paperclip.example.test")
    monkeypatch.setenv("PAPERCLIP_BRIDGE_API_KEY", "sample-not-a-credential")
    return runpy.run_path(str(REPORT_TOOL))["report_task"]


@pytest.mark.parametrize(
    ("status", "hint"),
    [(404, "without the title"), (409, "current run ID")],
)
def test_rejection_tells_agent_how_to_recover(report_tool, monkeypatch, status, hint):
    def rejected(command, *, env, **_kwargs):
        assert command[command.index("--issue") + 1] == "CAM-1 Task title"
        assert env["PAPERCLIP_RUN_ID"] == "00000000-0000-4000-8000-000000000001"
        return subprocess.CompletedProcess(
            command,
            1,
            stdout=json.dumps({"status": status, "details": "arbitrary server text"}),
        )

    monkeypatch.setattr(subprocess, "run", rejected)
    with pytest.raises(ToolError, match=f"HTTP {status}") as error:
        report_tool(
            "CAM-1 Task title",
            "done",
            "Result",
            UUID("00000000-0000-4000-8000-000000000001"),
        )
    assert hint in str(error.value)
    assert "arbitrary server text" not in str(error.value)
