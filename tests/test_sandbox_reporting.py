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
    monkeypatch.setenv("PAPERCLIP_API_URL", "http://paperclip.example.test")
    monkeypatch.setenv("PAPERCLIP_BRIDGE_API_KEY", "sample-not-a-credential")
    return runpy.run_path(str(REPORT_TOOL))["report_task"]


def test_not_found_tells_agent_how_to_recover(report_tool, monkeypatch):
    def rejected(command, *, env, **_kwargs):
        assert command[command.index("--issue") + 1] == "CAM-1 Task title"
        assert env["PAPERCLIP_RUN_ID"] == "00000000-0000-4000-8000-000000000001"
        return subprocess.CompletedProcess(
            command,
            1,
            stdout=json.dumps({"status": 404, "details": "arbitrary server text"}),
        )

    monkeypatch.setattr(subprocess, "run", rejected)
    reply = report_tool(
        "CAM-1 Task title",
        "done",
        "Result",
        UUID("00000000-0000-4000-8000-000000000001"),
    )
    assert reply["status"] == 404
    assert "without the title" in reply["error"]
    assert "arbitrary server text" not in reply["error"]
