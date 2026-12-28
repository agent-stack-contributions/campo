"""Expose Paperclip's task reporting helper and read-only document access as Hermes MCP tools."""

import json
import os
import re
import subprocess
import urllib.error
import urllib.parse
import urllib.request
from typing import Literal
from uuid import UUID

from mcp.server.mcpserver import MCPServer  # type: ignore[import-not-found]
from mcp.server.mcpserver.exceptions import ToolError  # type: ignore[import-not-found]

server = MCPServer("Paperclip reporting", log_level="WARNING")

# Matches Paperclip's `issueDocumentKeySchema` in packages/shared/src/validators/issue.ts.
_DOCUMENT_KEY_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
# Allow only canonical Paperclip issue keys (`CAM-42`) or hyphenated UUIDs so
# dot segments (`.` / `..`), paths, and query characters never reach request URLs.
_ISSUE_KEY_RE = re.compile(r"^[A-Za-z][A-Za-z0-9]*-[1-9][0-9]*$")
_UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
# Cap returned document bodies at 256 KiB so a large artifact cannot exhaust a
# reviewer's context window while keeping normal evidence reports intact. Allow
# extra wire headroom so valid JSON envelopes around a large body parse cleanly
# before truncating the body text.
MAX_DOCUMENT_BODY_BYTES = 256 * 1024
MAX_DOCUMENT_RESPONSE_BYTES = 2 * 1024 * 1024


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
    environment = {key: os.environ[key] for key in ("PATH", "PAPERCLIP_BRIDGE_API_KEY")}
    # The helper checks the whole URL suffix, so a host named api needs an explicit path.
    environment["PAPERCLIP_API_URL"] = f"{_paperclip_origin()}/api"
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


def _paperclip_origin() -> str:
    parts = urllib.parse.urlsplit(os.environ["PAPERCLIP_API_URL"])
    path = parts.path.rstrip("/").removesuffix("/api")
    return parts._replace(path=path).geturl()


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
            f"{_paperclip_origin()}/api/issues/{urllib.parse.quote(issue, safe='')}",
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


def _validate_issue_ref(issue: str) -> str:
    if not isinstance(issue, str) or any(ch in issue for ch in ("\n", "\r", "\x00")):
        raise ToolError(
            "Invalid issue identifier. Supply a Paperclip issue key (for example CAM-42) or UUID."
        )
    cleaned = issue.strip()
    if not (_ISSUE_KEY_RE.fullmatch(cleaned) or _UUID_RE.fullmatch(cleaned)):
        raise ToolError(
            "Invalid issue identifier. Supply a Paperclip issue key (for example CAM-42) or UUID."
        )
    return cleaned


def _validate_document_key(key: str) -> str:
    cleaned = key.strip().lower() if isinstance(key, str) else ""
    if not _DOCUMENT_KEY_RE.fullmatch(cleaned):
        raise ToolError(
            "Invalid document key. Use 1-64 lowercase letters, digits, '_' or '-' starting with a letter or digit."
        )
    return cleaned


def _document_http_error(status: int, target: str) -> str:
    if status == 401:
        return "Paperclip rejected the request (HTTP 401). Check this agent's reporting credential."
    if status == 403:
        return f"Paperclip denied read access to {target} (HTTP 403)."
    if status == 404:
        return f"Paperclip could not find {target} (HTTP 404)."
    return f"Paperclip rejected the read request for {target} (HTTP {status})."


def _read_paperclip_json(api_path: str, target: str) -> object:
    base_url = _paperclip_origin()
    request = urllib.request.Request(  # noqa: S310 -- configured API URL
        f"{base_url}{api_path}",
        headers={
            "Authorization": f"Bearer {os.environ['PAPERCLIP_BRIDGE_API_KEY']}",
            "Accept": "application/json",
        },
        method="GET",
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as response:  # noqa: S310
            raw = response.read(MAX_DOCUMENT_RESPONSE_BYTES + 1)
    except urllib.error.HTTPError as error:
        raise ToolError(_document_http_error(error.code, target)) from None
    except Exception:
        raise ToolError(f"Could not read {target} from Paperclip.") from None
    if len(raw) > MAX_DOCUMENT_RESPONSE_BYTES:
        raise ToolError(
            f"Paperclip returned more than {MAX_DOCUMENT_RESPONSE_BYTES} bytes for {target}."
        )
    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise ToolError(f"Paperclip returned invalid JSON for {target}.") from None


def _truncate_utf8(text: str, limit: int) -> tuple[str, bool]:
    encoded = text.encode("utf-8")
    if len(encoded) <= limit:
        return text, False
    return encoded[:limit].decode("utf-8", errors="ignore"), True


@server.tool()  # type: ignore[untyped-decorator]
def list_issue_documents(issue: str) -> dict[str, object]:
    """List documents attached to an issue readable by this profile's task_bridge key.

    Paperclip scopes `task_bridge` document reads (`PAPERCLIP_BRIDGE_API_KEY`) to
    assigned issues, bridge-created issues, and directly linked blocker, sibling,
    or parent issues (respecting project, parent, and privacy boundaries).
    """
    issue_ref = _validate_issue_ref(issue)
    encoded_issue = urllib.parse.quote(issue_ref, safe="")
    payload = _read_paperclip_json(
        f"/api/issues/{encoded_issue}/documents",
        f"documents on issue {issue_ref}",
    )
    if not isinstance(payload, list):
        raise ToolError("Paperclip returned an unexpected document list format.")
    documents = [
        {
            "key": doc.get("key"),
            "title": doc.get("title"),
            "format": doc.get("format"),
            "latestRevisionNumber": doc.get("latestRevisionNumber"),
            "updatedAt": doc.get("updatedAt"),
        }
        for doc in payload
        if isinstance(doc, dict)
    ]
    return {"issue": issue_ref, "documents": documents}


@server.tool()  # type: ignore[untyped-decorator]
def get_issue_document(issue: str, key: str) -> dict[str, object]:
    """Read one document from an issue readable by this profile's task_bridge key.

    Paperclip scopes `task_bridge` document reads (`PAPERCLIP_BRIDGE_API_KEY`) to
    assigned issues, bridge-created issues, and directly linked blocker, sibling,
    or parent issues (respecting project, parent, and privacy boundaries).
    """
    issue_ref = _validate_issue_ref(issue)
    doc_key = _validate_document_key(key)
    encoded_issue = urllib.parse.quote(issue_ref, safe="")
    encoded_key = urllib.parse.quote(doc_key, safe="")
    payload = _read_paperclip_json(
        f"/api/issues/{encoded_issue}/documents/{encoded_key}",
        f"document '{doc_key}' on issue {issue_ref}",
    )
    if not isinstance(payload, dict):
        raise ToolError("Paperclip returned an unexpected document format.")
    raw_body = payload.get("body")
    body_text = raw_body if isinstance(raw_body, str) else ""
    body, truncated = _truncate_utf8(body_text, MAX_DOCUMENT_BODY_BYTES)
    return {
        "issue": issue_ref,
        "key": payload.get("key", doc_key),
        "title": payload.get("title"),
        "format": payload.get("format"),
        "body": body,
        "latestRevisionNumber": payload.get("latestRevisionNumber"),
        "updatedAt": payload.get("updatedAt"),
        "truncated": truncated,
    }


if __name__ == "__main__":
    server.run()
