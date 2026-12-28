"""Check the feedback Hermes gets after a rejected Paperclip report."""

import io
import json
import runpy
import subprocess
import sys
import urllib.error
import urllib.request
from email.message import Message
from pathlib import Path
from types import ModuleType, SimpleNamespace
from uuid import UUID

import pytest

REPORT_TOOL = (
    Path(__file__).resolve().parents[1]
    / "components/agent-runtime/hermes/hire/report.py"
)
POLICY_EXAMPLE = (
    Path(__file__).resolve().parents[1]
    / "components/agent-runtime/hermes/hire/policy.example.json"
)


class ToolError(Exception):
    """Stand in for the MCP SDK's tool execution error."""


@pytest.fixture(params=["/", "/api/"])
def report_module(monkeypatch, request):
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

    def unreachable(*_a, **_k):
        raise OSError("no network in tests")

    monkeypatch.setattr(urllib.request, "urlopen", unreachable)
    monkeypatch.setenv("PAPERCLIP_API_URL", "http://api" + request.param)
    monkeypatch.setenv("PAPERCLIP_BRIDGE_API_KEY", "sample-not-a-credential")
    return runpy.run_path(str(REPORT_TOOL))


@pytest.fixture
def report_tool(report_module):
    return report_module["report_task"]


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
        assert env["PAPERCLIP_API_URL"] == "http://api/api"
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


def stub_paperclip(monkeypatch, report_tool, issue, calls):
    """Serve `issue` for the read and record helper calls; None makes the read fail."""

    def urlopen(request, timeout):
        if issue is None:
            raise OSError("unreachable")
        calls.append(("GET", request.full_url))
        return io.BytesIO(json.dumps(issue).encode())

    def update(command, **_kwargs):
        calls.append(("helper", command[command.index("--status") + 1]))
        return subprocess.CompletedProcess(
            command, 0, stdout='{"issue":{"status":"blocked"}}'
        )

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(subprocess, "run", update)


RUN = UUID("00000000-0000-4000-8000-000000000001")


def test_blocked_report_with_all_blockers_done_is_not_sent(report_tool, monkeypatch):
    # CAM-22: blockers done, no review policy. Each blocked report re-woke the agent.
    calls: list[object] = []
    issue = {"blockedBy": [{"status": "done"}, {"status": "cancelled"}]}
    stub_paperclip(monkeypatch, report_tool, issue, calls)
    result = report_tool("CAM-22", "blocked", "No review path.", RUN)
    assert result["sent"] is False
    assert calls == [("GET", "http://api/api/issues/CAM-22")]


@pytest.mark.parametrize(
    "issue",
    [
        {"blockedBy": [{"status": "done"}, {"status": "blocked"}]},
        {
            "blockedBy": [{"status": "done"}],
            "executionBlocker": {"kind": "decision", "id": "dec-1"},
        },
        {"blockedBy": []},
        {},
        None,
    ],
)
def test_blocked_report_still_sent_when_a_blocker_is_open_or_unknown(
    report_tool, monkeypatch, issue
):
    calls: list[object] = []
    stub_paperclip(monkeypatch, report_tool, issue, calls)
    assert report_tool("CAM-22", "blocked", "Waiting.", RUN, "Do X") == {
        "issue": {"status": "blocked"}
    }
    assert ("helper", "blocked") in calls


def test_non_blocked_reports_do_not_read_the_issue(report_tool, monkeypatch):
    calls: list[object] = []
    stub_paperclip(monkeypatch, report_tool, {"blockedBy": [{"status": "done"}]}, calls)
    report_tool("CAM-22", "done", "Finished.", RUN)
    assert calls == [("helper", "done")]


def test_stage_helper_is_idempotent_and_preserves_output_on_source_drift(tmp_path):
    recipe = (
        Path(__file__).resolve().parents[1]
        / "components/orchestration/paperclip/reporting"
    )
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


def test_list_issue_documents_returns_bounded_metadata(report_module, monkeypatch):
    seen: list[tuple[str, str, str | None]] = []

    def fake_urlopen(request, timeout):
        assert timeout == 10
        seen.append(
            (
                request.get_method(),
                request.full_url,
                request.get_header("Authorization"),
            )
        )
        payload = [
            {
                "key": "evidence-log",
                "title": "Evidence Log",
                "format": "markdown",
                "latestRevisionNumber": 3,
                "updatedAt": "2026-12-21T10:00:00Z",
                "body": "omitted from listing",
                "companyId": "hidden",
            }
        ]
        return io.BytesIO(json.dumps(payload).encode())

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    result = report_module["list_issue_documents"]("CAM-42")
    assert seen == [
        (
            "GET",
            "http://api/api/issues/CAM-42/documents",
            "Bearer sample-not-a-credential",
        )
    ]
    assert result == {
        "issue": "CAM-42",
        "documents": [
            {
                "key": "evidence-log",
                "title": "Evidence Log",
                "format": "markdown",
                "latestRevisionNumber": 3,
                "updatedAt": "2026-12-21T10:00:00Z",
            }
        ],
    }


def test_get_issue_document_normalizes_key_and_truncates_large_body(
    report_module, monkeypatch
):
    seen: list[str] = []
    oversized = "a" * (report_module["MAX_DOCUMENT_BODY_BYTES"] + 128)

    def fake_urlopen(request, timeout):
        seen.append(request.full_url)
        payload = {
            "key": "test_report",
            "title": "Test Report",
            "format": "markdown",
            "body": oversized,
            "latestRevisionNumber": 2,
            "updatedAt": "2026-12-21T10:05:00Z",
        }
        return io.BytesIO(json.dumps(payload).encode())

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    result = report_module["get_issue_document"]("CAM-42", "  Test_Report  ")
    assert seen == ["http://api/api/issues/CAM-42/documents/test_report"]
    assert result["key"] == "test_report"
    assert result["truncated"] is True
    assert (
        len(result["body"].encode("utf-8")) == report_module["MAX_DOCUMENT_BODY_BYTES"]
    )


@pytest.mark.parametrize(
    "bad_issue",
    [
        "",
        "   ",
        ".",
        "..",
        "../secret",
        "a.b",
        "CAM-0",
        "CAM-1/docs",
        "CAM-1\\docs",
        "CAM-1?x=1",
        "CAM-1\n",
        "CAM-1 Task title",
    ],
)
def test_document_tools_reject_invalid_issue_refs(report_module, bad_issue):
    with pytest.raises(ToolError, match="Invalid issue identifier"):
        report_module["list_issue_documents"](bad_issue)
    with pytest.raises(ToolError, match="Invalid issue identifier"):
        report_module["get_issue_document"](bad_issue, "plan")


def test_document_tools_accept_canonical_uuid_issue_ref(report_module, monkeypatch):
    issue_uuid = "00000000-0000-4000-8000-000000000042"
    seen: list[str] = []

    def fake_urlopen(request, timeout):
        seen.append(request.full_url)
        return io.BytesIO(json.dumps([]).encode())

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    result = report_module["list_issue_documents"](issue_uuid)
    assert seen == [f"http://api/api/issues/{issue_uuid}/documents"]
    assert result == {"issue": issue_uuid, "documents": []}


@pytest.mark.parametrize(
    "bad_key",
    ["", "   ", "../plan", "-leading", "_leading", "has space", "a.b", "x" * 65],
)
def test_get_issue_document_rejects_invalid_keys(report_module, bad_key):
    with pytest.raises(ToolError, match="Invalid document key"):
        report_module["get_issue_document"]("CAM-42", bad_key)


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (401, "HTTP 401"),
        (403, "denied read access"),
        (404, "could not find"),
        (500, "HTTP 500"),
    ],
)
def test_document_tools_sanitize_http_errors(
    report_module, monkeypatch, status, expected
):
    def fake_urlopen(request, timeout):
        raise urllib.error.HTTPError(
            request.full_url,
            status,
            "secret server error text",
            hdrs=Message(),
            fp=io.BytesIO(b"secret response body"),
        )

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    with pytest.raises(ToolError, match=expected) as error:
        report_module["get_issue_document"]("CAM-42", "evidence")
    assert "secret server error text" not in str(error.value)
    assert "secret response body" not in str(error.value)


def test_document_tools_sanitize_network_errors(report_module, monkeypatch):
    def fake_urlopen(*_args, **_kwargs):
        raise OSError("internal socket path")

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    with pytest.raises(ToolError, match="Could not read") as error:
        report_module["list_issue_documents"]("CAM-42")
    assert "internal socket path" not in str(error.value)


def test_policy_example_allowlists_only_report_and_readonly_document_tools():
    policy = json.loads(POLICY_EXAMPLE.read_text(encoding="utf-8"))
    include = policy["profileConfig"]["mcp_servers"]["paperclip"]["tools"]["include"]
    assert include == [
        "report_task",
        "list_issue_documents",
        "get_issue_document",
    ]


def test_native_helper_patch_url(report_tool, monkeypatch, tmp_path):
    preload = tmp_path / "capture.mjs"
    preload.write_text(
        "globalThis.fetch = (url, opts) => {\n"
        '  const run = opts.headers["X-Paperclip-Run-Id"];\n'
        "  console.log(JSON.stringify({url, method: opts.method, run}));\n"
        "  process.exit(0);\n"
        "};\n"
    )
    run = subprocess.run

    def intercept(command, **kwargs):
        if not Path(command[1]).is_file():
            pytest.skip("Native task helper not installed")
        return run([command[0], "--import", str(preload), *command[1:]], **kwargs)

    monkeypatch.setattr(subprocess, "run", intercept)
    run_id = UUID("00000000-0000-4000-8000-000000000001")
    assert report_tool("CAM-1", "done", "Result", run_id) == {
        "url": "http://api/api/issues/CAM-1",
        "method": "PATCH",
        "run": str(run_id),
    }
