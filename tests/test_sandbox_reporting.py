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
    ("status", "disposition", "hint"),
    [
        (404, "done", "without the title"),
        (409, "done", "current run ID"),
        (422, "blocked", "Supply a next action"),
        (422, "in_review", "Set up a review in Paperclip"),
    ],
)
def test_rejection_tells_agent_how_to_recover(
    report_tool, monkeypatch, status, disposition, hint
):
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
            disposition,
            "Result",
            UUID("00000000-0000-4000-8000-000000000001"),
        )
    assert hint in str(error.value)
    assert "arbitrary server text" not in str(error.value)


def test_blocked_report_passes_action_to_native_helper(report_tool, monkeypatch):
    action = "Retry after the package mirror is back online."
    run_id = UUID("00000000-0000-4000-8000-000000000001")

    def update(command, *, env, **kwargs):
        assert command[2:7] == [
            "update-status",
            "--issue",
            "CAM-1",
            "--status",
            "blocked",
        ]
        assert command[-1] == f"--unblock-action={action}"
        assert env["PAPERCLIP_RUN_ID"] == str(run_id)
        assert kwargs["input"] == "The mirror is unavailable."
        return subprocess.CompletedProcess(
            command, 0, stdout='{"issue":{"status":"blocked"}}'
        )

    monkeypatch.setattr(subprocess, "run", update)
    assert report_tool(
        "CAM-1", "blocked", "The mirror is unavailable.", run_id, action
    ) == {"issue": {"status": "blocked"}}


def test_stage_helper_is_idempotent_and_preserves_output_on_source_drift(tmp_path):
    recipe = REPORT_TOOL.parents[2] / "recipes/paperclip-reporting"
    source = tmp_path / "source"
    helper_path = (
        "packages/adapters/hermes/skills/paperclip-task-bridge/paperclip-task.mjs"
    )
    helper = source / helper_path
    helper.parent.mkdir(parents=True)
    helper.write_text("before\n")
    patch = tmp_path / "fixture.patch"
    patch.write_text(
        f"diff --git a/{helper_path} b/{helper_path}\n"
        f"--- a/{helper_path}\n"
        f"+++ b/{helper_path}\n"
        "@@ -1 +1 @@\n-before\n+after\n"
    )
    destination = tmp_path / "staged"
    command = [
        "sh",
        str(recipe / "stage-helper.sh"),
        str(source),
        str(destination),
        str(patch),
    ]

    first = subprocess.run(  # noqa: S603 -- only synthetic paths and content
        command, check=True, capture_output=True, text=True, timeout=10
    )
    second = subprocess.run(  # noqa: S603 -- the same inputs must converge
        command, check=True, capture_output=True, text=True, timeout=10
    )
    staged = destination / helper.name
    assert first.stdout.strip() == "updated"
    assert second.stdout == ""
    assert staged.read_bytes() == b"after\n"
    assert helper.read_bytes() == b"before\n"

    helper.write_text("unrelated content\n")
    drift = subprocess.run(  # noqa: S603 -- exercise the synthetic context mismatch
        command, check=False, capture_output=True, timeout=10
    )
    assert drift.returncode != 0
    assert staged.read_bytes() == b"after\n"
