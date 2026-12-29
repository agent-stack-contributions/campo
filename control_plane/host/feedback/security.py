"""Fail-closed redaction, fingerprints, and host-only GitHub transport."""

from __future__ import annotations

import hashlib
import json
import re
import stat
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from http.client import HTTPException
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request

from control_plane.host.feedback.tenants import TenantDenylist
from skills.field_feedback import field_feedback as field_scanner

# Character limits keep each draft reviewable and bound GitHub request size.
# Longer text is rejected rather than making review or delivery unbounded; test
# multibyte and JSON-escaped input before changing these limits.
MAX_TITLE_LENGTH = 200
MAX_BODY_LENGTH = 20_000
# A 2 MB response cap prevents a large issue list from exhausting host memory;
# exceeding it refuses deduplication. Test oversized responses before raising it.
MAX_OPEN_ISSUES_RESPONSE_BYTES = 2_000_000
# Only the 100 newest open issues are compared, bounding deduplication work.
# More pages can delay reports and miss older duplicates; test pagination before
# changing the page size.
OPEN_ISSUES_PAGE_SIZE = 100
_REPOSITORY = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")


class FeedbackError(RuntimeError):
    """A safe, operator-actionable feedback failure."""


@dataclass(frozen=True)
class OpenIssue:
    """The minimum open-issue data needed for local fingerprint comparison."""

    number: int
    title: str
    body: str


Scanner = Callable[[str], field_scanner.ScanResult]


def validate_draft(title: Any, body: Any) -> tuple[str, str]:
    """Validate the two agent-supplied fields without reflecting their values."""
    if not isinstance(title, str) or not title.strip():
        raise FeedbackError("title must be a non-empty string")
    if not isinstance(body, str) or not body.strip():
        raise FeedbackError("body must be a non-empty string")
    title = title.strip()
    body = body.strip()
    if len(title) > MAX_TITLE_LENGTH or "\n" in title or "\r" in title:
        raise FeedbackError("title must be one line of at most 200 characters")
    if len(body) > MAX_BODY_LENGTH:
        raise FeedbackError("body must be at most 20000 characters")
    if "\x00" in title or "\x00" in body:
        raise FeedbackError("draft contains a null character")
    if any(ord(ch) < 0x20 and ch not in "\n\t" for ch in body):
        raise FeedbackError("body contains unsupported control characters")
    return title, body


def _normalized(text: str) -> str:
    return " ".join(text.casefold().split())


def fingerprints(title: str, body: str) -> tuple[str, str]:
    """Return exact-draft and title fingerprints without retaining either text."""
    exact = hashlib.sha256(
        (_normalized(title) + "\0" + _normalized(body)).encode("utf-8")
    ).hexdigest()
    title_hash = hashlib.sha256(_normalized(title).encode("utf-8")).hexdigest()
    return exact, title_hash


def scan_draft(
    title: str,
    body: str,
    denylist: TenantDenylist,
    *,
    scanner: Scanner | None = None,
    gitleaks_executable: str = "gitleaks",
) -> field_scanner.ScanResult:
    """Scan the exact outgoing text and return only safe finding metadata."""
    text = title + "\n" + body
    company = field_scanner.CompanyData(
        names=denylist.names,
        hostnames=denylist.hostnames,
        addresses=denylist.addresses,
    )
    local = field_scanner.scan_company_data(text, company)
    try:
        secret = (
            scanner(text)
            if scanner is not None
            else field_scanner.run_gitleaks(text, executable=gitleaks_executable)
        )
    except Exception:
        secret = field_scanner.ScanResult(error="secret scanner failed")
    if not isinstance(secret, field_scanner.ScanResult):
        secret = field_scanner.ScanResult(
            error="secret scanner returned invalid result"
        )
    return field_scanner.ScanResult(
        tuple(dict.fromkeys([*local.findings, *secret.findings])),
        local.error or secret.error,
    )


def safe_findings(scan: field_scanner.ScanResult) -> list[dict[str, Any]]:
    """Return categories and lines, never matched private values or draft text."""
    return [
        {
            "category": finding.category,
            "line": finding.line if finding.line is not None else "unknown",
        }
        for finding in scan.findings
    ]


def read_token(path: Path) -> str:
    """Read one raw PAT or GITHUB_TOKEN/GH_TOKEN assignment from a 0600 file."""
    try:
        if path.is_symlink() or not path.is_file():
            raise FeedbackError("feedback token file must be a regular file")
        mode = stat.S_IMODE(path.stat().st_mode)
        if mode != 0o600:
            raise FeedbackError("feedback token file must have 0600 permissions")
        raw = path.read_text(encoding="utf-8")
    except FeedbackError:
        raise
    except (OSError, UnicodeError) as error:
        raise FeedbackError("feedback token file could not be read") from error
    lines = [
        line.strip()
        for line in raw.splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]
    if len(lines) != 1:
        raise FeedbackError("feedback token file must contain one token")
    token = lines[0]
    for prefix in ("GITHUB_TOKEN=", "GH_TOKEN="):
        if token.startswith(prefix):
            token = token[len(prefix) :].strip()
            break
    if not token or any(ch.isspace() for ch in token):
        raise FeedbackError("feedback token file contains an invalid token")
    return token


def remote_duplicate(
    issues: list[OpenIssue], title: str, body: str
) -> OpenIssue | None:
    """Find an exact draft or same-title open issue without returning its text."""
    exact, title_hash = fingerprints(title, body)
    for issue in issues:
        issue_exact, issue_title = fingerprints(issue.title, issue.body)
        if exact == issue_exact or title_hash == issue_title:
            return issue
    return None


class GitHubFeedbackTransport:
    """Issues-only GitHub client whose credential never leaves the host."""

    def __init__(self, token: str, api_url: str = "https://api.github.com") -> None:
        self._client = field_scanner.GitHubIssueTransport(token, api_url)
        self.api_url = api_url.rstrip("/")

    def __repr__(self) -> str:
        return "GitHubFeedbackTransport(api_url=<configured>)"

    def create_issue(self, repo: str, title: str, body: str) -> dict[str, Any]:
        """Create only title and body through the existing no-redirect client."""
        result = self._client.create_issue(repo, title, body)
        if not isinstance(result, Mapping):
            raise field_scanner.DeliveryOutcomeUnknown("unreadable issue response")
        return dict(result)

    def list_open_issues(self, repo: str) -> list[OpenIssue]:
        """Read recent open issues for deduplication, discarding unrelated fields."""
        if not _REPOSITORY.fullmatch(repo):
            raise FeedbackError("invalid feedback repository")
        query = urlencode(
            {"state": "open", "per_page": str(OPEN_ISSUES_PAGE_SIZE), "sort": "created"}
        )
        request = Request(  # noqa: S310 -- validated GitHub API URL and repository
            f"{self.api_url}/repos/{repo}/issues?{query}",
            headers={
                "Accept": "application/vnd.github+json",
                "Authorization": f"Bearer {self._client.token}",
                "X-GitHub-Api-Version": "2022-11-28",
            },
            method="GET",
        )
        try:
            with self._client.opener.open(
                request, timeout=self._client.timeout
            ) as response:
                status = response.getcode()
                raw = response.read(MAX_OPEN_ISSUES_RESPONSE_BYTES + 1)
        except (HTTPError, URLError, OSError, HTTPException) as error:
            raise FeedbackError(
                "could not read open issues for deduplication"
            ) from error
        if (
            status is None
            or not 200 <= status < 300
            or len(raw) > MAX_OPEN_ISSUES_RESPONSE_BYTES
        ):
            raise FeedbackError("could not read open issues for deduplication")
        try:
            payload: Any = json.loads(raw)
        except (TypeError, UnicodeError, ValueError) as error:
            raise FeedbackError("GitHub returned unreadable open-issue data") from error
        if not isinstance(payload, list):
            raise FeedbackError("GitHub returned unreadable open-issue data")
        issues: list[OpenIssue] = []
        for item in payload:
            if not isinstance(item, dict) or "pull_request" in item:
                continue
            number = item.get("number")
            title = item.get("title")
            body = item.get("body")
            if (
                type(number) is int
                and isinstance(title, str)
                and (body is None or isinstance(body, str))
            ):
                # GitHub uses null for an empty issue body. It is still a valid
                # same-title deduplication candidate.
                issues.append(OpenIssue(number, title, body or ""))
        return issues
