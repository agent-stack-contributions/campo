"""Prepare, confirm, and submit sanitized issues to GitHub."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from http.client import HTTPException
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from skills.field_feedback.form import heading_labels
from skills.field_feedback.models import (
    CompanyData,
    DeliveryOutcomeUnknown,
    FieldFeedbackError,
    FormError,
    FormField,
    IssueTransport,
    PreparedSubmission,
    ScanError,
    Scanner,
    ScanResult,
)
from skills.field_feedback.scanner import (
    dedupe_findings,
    run_gitleaks,
    scan_company_data,
)

_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")

# The 15 s HTTP bound covers connection and response waits. A timeout is unknown
# outcome; test a delayed stand-in server before changing this limit.
_HTTP_TIMEOUT_SECONDS = 15.0


def _valid_repo(repo: str) -> bool:
    if not _REPO_RE.fullmatch(repo):
        return False
    owner, name = repo.split("/", 1)
    return owner not in {".", ".."} and name not in {".", ".."}


def prepare_submission(  # noqa: PLR0913 -- title, body, form, and two scan controls
    title: str,
    body: str,
    fields: Sequence[FormField],
    company: CompanyData,
    *,
    scanner: Scanner | None = None,
    gitleaks_executable: str = "gitleaks",
) -> PreparedSubmission:
    """Scan the exact outgoing title and body, failing closed on any error."""
    if not title.strip() or "\r" in title or "\n" in title:
        raise FormError("the issue title must be one non-empty line")
    if not any(form_field.id == "redaction_attestation" for form_field in fields):
        raise FormError("the form must include a redaction attestation field")
    expected_headings = tuple(form_field.label for form_field in fields)
    if heading_labels(body) != expected_headings:
        raise FormError("body headings do not match the issue form")
    scanned_text = title + "\n" + body
    local = scan_company_data(scanned_text, company)
    try:
        secret = (
            scanner(scanned_text)
            if scanner is not None
            else run_gitleaks(scanned_text, gitleaks_executable)
        )
    except Exception:
        secret = ScanResult(error="secret scanner failed")
    if not isinstance(secret, ScanResult):
        secret = ScanResult(error="secret scanner returned an invalid result")
    return PreparedSubmission(
        title=title,
        body=body,
        headings=expected_headings,
        scan=ScanResult(
            dedupe_findings([*local.findings, *secret.findings]),
            local.error or secret.error,
        ),
        scanned_text=scanned_text,
    )


def send_issue(
    submission: PreparedSubmission,
    *,
    repo: str,
    confirmed: bool,
    transport: IssueTransport,
) -> Mapping[str, Any]:
    """Send only the exact clean text after an explicit operator confirmation."""
    if not _valid_repo(repo):
        raise ValueError("invalid repository")
    if not confirmed:
        raise PermissionError("operator confirmation is required")
    if not submission.scan.clean:
        raise ScanError("the redaction scan did not pass")
    if submission.scanned_text != submission.title + "\n" + submission.body:
        raise ScanError("the text changed after it was scanned")
    if heading_labels(submission.body) != submission.headings:
        raise ScanError("the body headings changed after scanning")
    return transport.create_issue(repo, submission.title, submission.body)


class _NoRedirect(HTTPRedirectHandler):
    """Do not forward an Authorization header to a redirect target."""

    def redirect_request(  # noqa: PLR0913 -- urllib override
        self,
        req: Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> Request | None:
        return None


DEFAULT_API_URL = "https://api.github.com"
_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})


def validate_api_url(api_url: str) -> str:
    """Restrict outgoing tokens to api.github.com (HTTPS) or loopback test servers."""
    parsed = urlsplit(api_url)
    try:
        port = parsed.port
    except ValueError as error:
        raise ValueError("invalid GitHub API URL") from error
    if (
        not parsed.netloc
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
        or parsed.path not in {"", "/"}
    ):
        raise ValueError("invalid GitHub API URL")
    host = parsed.hostname
    is_github = (
        parsed.scheme == "https" and host == "api.github.com" and port in {None, 443}
    )
    is_loopback = parsed.scheme in {"http", "https"} and host in _LOOPBACK_HOSTS
    if not (is_github or is_loopback):
        raise ValueError("invalid GitHub API URL")
    return api_url.rstrip("/")


class GitHubIssueTransport:
    """A small Issues-only GitHub API client with no redirect following."""

    def __init__(
        self,
        token: str,
        api_url: str = DEFAULT_API_URL,
        timeout: float = _HTTP_TIMEOUT_SECONDS,
    ) -> None:
        if not token:
            raise ValueError("a GitHub token is required")
        self.api_url = validate_api_url(api_url)
        self.timeout = timeout
        self.token = token
        self.opener = build_opener(_NoRedirect())

    def create_issue(self, repo: str, title: str, body: str) -> Mapping[str, Any]:
        """POST only title and body, distinguishing unknown delivery outcomes."""
        if not _valid_repo(repo):
            raise ValueError("invalid repository")
        request = Request(  # noqa: S310 -- scheme and repository are validated
            f"{self.api_url}/repos/{repo}/issues",
            data=json.dumps({"title": title, "body": body}).encode("utf-8"),
            headers={
                "Accept": "application/vnd.github+json",
                "Authorization": f"Bearer {self.token}",
                "Content-Type": "application/json",
                "X-GitHub-Api-Version": "2022-11-28",
            },
            method="POST",
        )
        try:
            with self.opener.open(request, timeout=self.timeout) as response:
                status = response.getcode()
                raw = response.read()
        except HTTPError as error:
            if error.code >= 500 or error.code < 400:
                raise DeliveryOutcomeUnknown(
                    "the issue creation outcome is unknown"
                ) from error
            raise FieldFeedbackError("GitHub rejected issue creation") from error
        except (URLError, OSError, HTTPException) as error:
            # The server may have received the POST before the connection failed.
            raise DeliveryOutcomeUnknown(
                "the issue creation outcome is unknown"
            ) from error
        if status is None or not 200 <= status < 300:
            raise DeliveryOutcomeUnknown("the issue creation outcome is unknown")
        try:
            result: Any = json.loads(raw)
        except (TypeError, UnicodeError, ValueError) as error:
            raise DeliveryOutcomeUnknown(
                "GitHub returned an unreadable success response"
            ) from error
        if not isinstance(result, dict) or type(result.get("number")) is not int:
            raise DeliveryOutcomeUnknown(
                "GitHub returned an unreadable success response"
            )
        return result
