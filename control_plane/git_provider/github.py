"""GitHub REST v3 Git host provider built on `control_plane.clients.http`.

Normalizes GitHub reviews and check runs into the same dictionary shape that
`control_plane.delivery` and `control_plane.advisory.collect` expect, so
connected-host deployments can use GitHub (or GitHub Enterprise Server) without
requiring self-hosted Forgejo.
"""

import re
import sys
from typing import Any
from urllib.parse import urlsplit

from control_plane.clients.http import (
    ClientError,
    JsonClient,
    PageCapExceeded,
    Response,
)
from control_plane.git_provider.protocol import Row

DEFAULT_ORIGIN = "https://api.github.com"
API_VERSION = "2022-11-28"
DEFAULT_PER_PAGE = 100
# Hard ceiling of 200 pages (up to 20,000 items at per_page=100) matching Forgejo's
# pagination guard so a misbehaving server fails loudly instead of looping forever.
# Retest against a >20,000-item fixture before raising or lowering this cap.
DEFAULT_MAX_PAGES = 200
_NEXT_LINK = re.compile(r'<([^>]+)>\s*;\s*rel="?next"?')

_REVIEW_STATES = {
    "APPROVED": "APPROVED",
    "CHANGES_REQUESTED": "REQUEST_CHANGES",
    "COMMENTED": "COMMENT",
    "DISMISSED": "DISMISSED",
    "PENDING": "PENDING",
}
# Match GitHub branch-protection semantics for completed check runs:
# - `skipped` and `neutral` map to `success` because path-filtered workflows (such as
#   optional docs or native-install jobs) conclude `skipped` when untouched; the
#   trade-off is that a misconfigured required workflow that self-skips also reads as
#   passing, so enforce workflow triggers in branch protection.
# - `cancelled`, `stale`, and unknown conclusions fall through to `error` so aborted
#   or incomplete runs block merge instead of silently passing.
# Retest tests/test_git_provider.py and tests/test_delivery_checks.py before
# changing either conclusion set.
_SUCCESS_CONCLUSIONS = frozenset({"success", "neutral", "skipped"})
_FAILURE_CONCLUSIONS = frozenset({"failure", "timed_out", "action_required"})


def _next_path(link_header: str, expected_origin: str) -> str | None:
    """Extract the next-page path+query if and only if its origin matches `expected_origin`."""
    match = _NEXT_LINK.search(link_header)
    if not match:
        return None
    target = urlsplit(match.group(1))
    origin = urlsplit(expected_origin)
    if (target.scheme, target.netloc) != (origin.scheme, origin.netloc):
        raise RuntimeError(
            "GitHub pagination Link header pointed to a different origin."
        )
    path = target.path or "/"
    return f"{path}?{target.query}" if target.query else path


def normalize_review(raw: Row) -> Row:
    """Map a GitHub PR review onto the canonical verdict shape."""
    state = str(raw.get("state") or "").upper()
    return {
        **raw,
        "state": _REVIEW_STATES.get(state, state),
        "dismissed": state == "DISMISSED",
        "stale": False,
    }


def normalize_commit_status(raw: Row, sha: str) -> Row:
    """Map a GitHub legacy commit status (`state`) onto canonical (`status`)."""
    return {
        "context": raw.get("context"),
        "status": raw.get("state"),
        "commit_id": sha,
        "created_at": raw.get("created_at") or raw.get("updated_at"),
    }


def _map_run_status(raw_status: Any, raw_conclusion: Any) -> str:
    run_status = str(raw_status or "").lower()
    conclusion = str(raw_conclusion or "").lower()
    if run_status != "completed":
        return "pending"
    if conclusion in _SUCCESS_CONCLUSIONS:
        return "success"
    if conclusion in _FAILURE_CONCLUSIONS:
        return "failure"
    return "error"


def normalize_check_run(raw: Row, sha: str) -> Row:
    """Map a GitHub Actions / Checks API run onto a canonical commit status row."""
    return {
        "context": raw.get("name"),
        "status": _map_run_status(raw.get("status"), raw.get("conclusion")),
        "commit_id": sha,
        "created_at": raw.get("completed_at") or raw.get("started_at"),
    }


def normalize_workflow_run(raw: Row, sha: str) -> Row:
    """Map a GitHub Actions workflow run onto a canonical commit status row."""
    return {
        "context": raw.get("name"),
        "status": _map_run_status(raw.get("status"), raw.get("conclusion")),
        "commit_id": sha,
        "created_at": raw.get("updated_at") or raw.get("run_started_at"),
    }


def _is_permission_403(response: Response) -> bool:
    """Return True only for token-scope HTTP 403s, never rate-limit or other errors."""
    if response.status != 403:
        return False
    headers = {key.lower(): str(value) for key, value in response.headers.items()}
    message = (
        str(response.data.get("message") or "").lower()
        if isinstance(response.data, dict)
        else ""
    )
    if (
        headers.get("x-ratelimit-remaining") == "0"
        or "retry-after" in headers
        or "rate limit" in message
    ):
        return False
    return (
        "x-accepted-github-permissions" in headers
        or "not accessible by personal access token" in message
        or "not accessible by integration" in message
    )


class GitHubProvider:
    """Read pull requests, reviews, checks, and files from GitHub REST v3."""

    def __init__(
        self,
        origin: str = DEFAULT_ORIGIN,
        token: str = "",
        *,
        client: JsonClient | None = None,
        max_pages: int = DEFAULT_MAX_PAGES,
        **options: Any,
    ) -> None:
        if max_pages < 1:
            raise ValueError("max_pages must be at least 1.")
        self.max_pages = max_pages
        self._warned_check_runs_fallback = False
        if client is not None:
            self.client = client
            return
        headers = {
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": API_VERSION,
            "User-Agent": "campo-control-plane",
            **(options.pop("headers", None) or {}),
        }
        auth = f"Bearer {token}" if token else None
        self.client = JsonClient(
            origin or DEFAULT_ORIGIN,
            auth_header=auth,
            headers=headers,
            **options,
        )

    def _paginate_list(self, path: str) -> list[Row]:
        joiner = "&" if "?" in path else "?"
        next_url: str | None = f"{path}{joiner}per_page={DEFAULT_PER_PAGE}"
        items: list[Row] = []
        for _ in range(self.max_pages):
            if next_url is None:
                return items
            response = self.client.request("GET", next_url)
            if response.status != 200 or not isinstance(response.data, list):
                raise ClientError("GET", next_url, response.status)
            items.extend(row for row in response.data if isinstance(row, dict))
            next_url = _next_path(response.headers.get("link", ""), self.client.origin)
            if next_url is None:
                return items
        raise PageCapExceeded(
            f"GET {path.split('?')[0]} needs more than {self.max_pages} pages."
        )

    def _paginate_workflow_runs(self, owner: str, repo: str, sha: str) -> list[Row]:
        path = f"/repos/{owner}/{repo}/actions/runs?head_sha={sha}"
        next_url: str | None = f"{path}&per_page={DEFAULT_PER_PAGE}"
        items: list[Row] = []
        for _ in range(self.max_pages):
            if next_url is None:
                return items
            response = self.client.request("GET", next_url)
            if _is_permission_403(response):
                if not self._warned_check_runs_fallback:
                    self._warned_check_runs_fallback = True
                    print(
                        "GitHub check runs and Actions runs are inaccessible with "
                        "the current token; falling back to legacy commit statuses.",
                        file=sys.stderr,
                    )
                return []
            if response.status != 200 or not isinstance(response.data, dict):
                raise ClientError("GET", next_url, response.status)
            runs = response.data.get("workflow_runs") or []
            if not isinstance(runs, list):
                raise ClientError("GET", next_url, response.status)
            items.extend(
                normalize_workflow_run(row, sha)
                for row in runs
                if isinstance(row, dict)
            )
            next_url = _next_path(response.headers.get("link", ""), self.client.origin)
            if next_url is None:
                return items
        raise PageCapExceeded(f"GET {path} needs more than {self.max_pages} pages.")

    def _paginate_check_runs(self, owner: str, repo: str, sha: str) -> list[Row]:
        path = f"/repos/{owner}/{repo}/commits/{sha}/check-runs"
        next_url: str | None = f"{path}?per_page={DEFAULT_PER_PAGE}"
        items: list[Row] = []
        for _ in range(self.max_pages):
            if next_url is None:
                return items
            response = self.client.request("GET", next_url)
            # GitHub fine-grained personal access tokens cannot be granted
            # `checks:read`. Fall back to Actions workflow runs (if granted) or
            # legacy commit statuses; `delivery.states.check` never treats an
            # empty status list as passing CI.
            if _is_permission_403(response):
                return self._paginate_workflow_runs(owner, repo, sha)
            if response.status != 200 or not isinstance(response.data, dict):
                raise ClientError("GET", next_url, response.status)
            runs = response.data.get("check_runs") or []
            if not isinstance(runs, list):
                raise ClientError("GET", next_url, response.status)
            items.extend(
                normalize_check_run(row, sha) for row in runs if isinstance(row, dict)
            )
            next_url = _next_path(response.headers.get("link", ""), self.client.origin)
            if next_url is None:
                return items
        raise PageCapExceeded(f"GET {path} needs more than {self.max_pages} pages.")

    def list_open_pulls(self, owner: str, repo: str) -> list[Row]:
        return self._paginate_list(f"/repos/{owner}/{repo}/pulls?state=open")

    def get_pull(self, owner: str, repo: str, number: int) -> Row:
        result = self.client.call(f"/repos/{owner}/{repo}/pulls/{number}")
        if not isinstance(result, dict):
            raise ValueError("GitHub pull response must be a JSON object")
        return result

    def list_reviews(self, owner: str, repo: str, number: int) -> list[Row]:
        rows = self._paginate_list(f"/repos/{owner}/{repo}/pulls/{number}/reviews")
        return [normalize_review(row) for row in rows]

    def list_statuses(self, owner: str, repo: str, sha: str) -> list[Row]:
        combined = self.client.call(f"/repos/{owner}/{repo}/commits/{sha}/status")
        legacy: list[Row] = []
        if isinstance(combined, dict):
            for entry in combined.get("statuses") or []:
                if isinstance(entry, dict):
                    legacy.append(normalize_commit_status(entry, sha))
        checks = self._paginate_check_runs(owner, repo, sha)
        return [*legacy, *checks]

    def get_combined_status(self, owner: str, repo: str, sha: str) -> Row:
        return {"statuses": self.list_statuses(owner, repo, sha)}

    def list_files(self, owner: str, repo: str, number: int) -> list[Row]:
        return self._paginate_list(f"/repos/{owner}/{repo}/pulls/{number}/files")
