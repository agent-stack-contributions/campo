"""Unit tests for the Paperclip task_bridge linked document read patch."""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PATCH_PATH = (
    ROOT
    / "components/orchestration/paperclip/image/paperclip-task-bridge-linked-doc-read.patch"
)
SERIES_PATH = ROOT / "components/orchestration/paperclip/image/series"
REPORT_PATH = ROOT / "components/agent-runtime/hermes/hire/report.py"


def _patch_section(file_path: str) -> str:
    patch = PATCH_PATH.read_text(encoding="utf-8")
    return patch.split(f"+++ b/{file_path}\n", 1)[1].split("diff --git ", 1)[0]


def test_patch_is_listed_in_series() -> None:
    lines = [
        line.strip()
        for line in SERIES_PATH.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]
    assert "paperclip-task-bridge-linked-doc-read.patch reporting-line" in lines


def test_authorization_scopes_linked_document_reads_narrowly() -> None:
    authz = _patch_section("server/src/services/authorization.ts")
    assert '"issue_document:read"' in authz
    assert "issueMatchesTaskBridgeLinkedDocumentReadBoundary" in authz
    assert "parentIssueMatchesTaskBridgeBoundary(" in authz
    assert 'ne(issues.status, "cancelled")' in authz
    assert 'eq(issueRelations.type, "blocks")' in authz
    assert (
        'effectiveInput.action !== "issue:read" && effectiveInput.action !== "issue_document:read"'
        in authz
    )
    assert (
        'action: input.action === "issue_document:read" ? "issue:read" : input.action'
        in authz
    )
    # Ensure existing issue:read / issue:comment / issue:mutate boundary stays unchanged.
    assert (
        'denyBridge("Task bridge key can only access assigned or bridge-created issues.")'
        in authz
    )
    assert not any(
        line.startswith("-") and "issueMatchesTaskBridgeWriteBoundary" in line
        for line in authz.splitlines()
    )


def test_routes_only_widen_document_list_and_get() -> None:
    routes = _patch_section("server/src/routes/issues.ts")
    assert "assertIssueDocumentReadAllowed" in routes
    # Exactly 2 route call sites + 1 function declaration + 1 type union entry.
    assert routes.count("await assertIssueDocumentReadAllowed(req, res, issue)") == 2
    assert "/issues/:id/documents/:key/annotations" not in routes
    assert "/issues/:id/documents/:key/revisions" not in routes


def test_key_cannot_open_documents_through_a_link_its_agent_made() -> None:
    authz = _patch_section("server/src/services/authorization.ts")
    assert "ne(issues.createdByAgentId, input.actorAgentId)" in authz
    assert "ne(issueRelations.createdByAgentId, input.actorAgentId)" in authz
    # An edit keeps other actors' links, so it cannot claim or lose their origin.
    issues = _patch_section("server/src/services/issues.ts")
    assert "inArray(issueRelations.issueId, removed)" in issues
    assert "+      added.map((blockerIssueId) => ({" in issues


def test_key_cannot_choose_the_parent_of_its_task() -> None:
    routes = _patch_section("server/src/routes/issues.ts")
    guard = routes.index("+      if (isTaskBridgeKeyActor(req) && req.body.parentId &&")
    denial = "Task bridge keys cannot move a task under another parent"
    # The check runs before the route looks up the named parent.
    assert guard < routes.index(denial) < routes.index("if (req.body.parentId) {")


def test_document_annotations_need_issue_read_access() -> None:
    routes = _patch_section("server/src/routes/issues.ts")
    assert (
        '+      !(await decideIssueAccess(req, issue, "issue:read")).allowed' in routes
    )


def test_report_tool_docstrings_document_linked_read_scope() -> None:
    text = REPORT_PATH.read_text(encoding="utf-8")
    assert text.count("directly linked blocker, sibling,") == 2
