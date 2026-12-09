"""Open or reopen one reviewer task for each pull request head without a review.

The check reads Forgejo and writes Paperclip. It keeps no state of its own, so a
scheduled run, a lead's heartbeat or a later webhook can all call it and get the
same result.
"""

import argparse
import json
import os
import re
import sys
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any
from urllib.error import HTTPError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

# Paperclip's only terminal issue statuses are "done" and "cancelled" (active states
# are backlog, todo, in_progress, in_review, blocked). Any other status is treated as
# still open, so a task closed under an unknown future terminal state would not be
# reopened until added here.
DONE = ("done", "cancelled")
# Forgejo caps a page at 50 by default. Paging stops at the first short page.
PAGE = 50
# Forgejo names a managed agent's account "pc-" plus its UUID without hyphens.
ACCOUNT = re.compile(
    r"^pc-([0-9a-f]{8})([0-9a-f]{4})([0-9a-f]{4})([0-9a-f]{4})([0-9a-f]{12})$"
)
# Review states that record a verdict on a commit. A COMMENT is not a verdict, and
# PENDING is an unsent draft.
VERDICTS = ("APPROVED", "REQUEST_CHANGES")
FAILED = "failed"

Call = Callable[..., Any]


@dataclass(frozen=True)
class Target:
    """One Forgejo repository paired with one Paperclip project."""

    owner: str
    repo: str
    company_id: str
    project_id: str
    default_reviewer: str


class _NoRedirect(HTTPRedirectHandler):
    """Refuse every HTTP redirect so bearer and Forgejo tokens never leave the origin."""

    def redirect_request(  # noqa: PLR0913 -- stdlib HTTPRedirectHandler signature
        self,
        req: Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> Request | None:
        raise HTTPError(req.full_url, code, msg, headers, fp)


def http(origin: str, header: str, extra: dict[str, str] | None = None) -> Call:
    """A JSON caller for one trusted origin. It never follows a redirect."""
    if urlsplit(origin).scheme not in ("http", "https"):
        raise ValueError("Expected an http or https origin.")
    opener = build_opener(ProxyHandler({}), _NoRedirect())

    def call(
        path: str, body: dict[str, Any] | None = None, method: str | None = None
    ) -> Any:
        request = Request(  # noqa: S310 -- scheme checked above
            origin.rstrip("/") + path,
            data=None if body is None else json.dumps(body).encode(),
            headers={
                "Authorization": header,
                "Content-Type": "application/json",
                **(extra or {}),
            },
            method=method,
        )
        try:
            with opener.open(request, timeout=15) as response:
                payload = response.read()
                return json.loads(payload) if payload else None
        except HTTPError as error:
            raise RuntimeError(
                f"{method or 'GET'} {path} returned HTTP {error.code}"
            ) from None
        except (OSError, ValueError) as error:
            raise RuntimeError(f"{method or 'GET'} {path} failed: {error}") from None

    return call


def pages(forge: Call, path: str) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    # Safety bound (~50k items) against a misbehaving server returning full pages
    # forever. Fail loudly if reached instead of silently skipping PRs; if a repository
    # legitimately exceeds this, raise the cap or follow Link headers and test it.
    for page in range(1, 1000):
        batch = forge(
            f"{path}{'&' if '?' in path else '?'}"
            + urlencode({"page": page, "limit": PAGE})
        )
        rows += batch
        if len(batch) < PAGE:
            return rows
    raise RuntimeError(f"GET {path} exceeded 1000-page safety limit")


def reviewed(reviews: list[dict[str, Any]], head: str, author: str = "") -> bool:
    """True when a live verdict from someone other than the author covers this commit.

    Forgejo marks a review stale once the head moves, so a review of an older commit
    never counts. A PENDING draft was never sent, and a COMMENT, such as the author's
    reply on a review thread, is no verdict, so neither counts. The author's own
    reviews never count.
    """
    return any(
        row.get("state") in VERDICTS
        and not (author and (row.get("user") or {}).get("login") == author)
        and not row.get("dismissed")
        and not row.get("stale")
        and row.get("commit_id") == head
        for row in reviews
    )


def reviewer(pull: dict[str, Any], default: str) -> str:
    """The requested reviewer's agent when Forgejo names one, else the default."""
    for person in pull.get("requested_reviewers") or []:
        match = ACCOUNT.match(person.get("login", ""))
        if match:
            return "-".join(match.groups())
    return default


def task(
    target: Target, pull: dict[str, Any], head: str, assignee: str
) -> dict[str, Any]:
    number = pull["number"]
    return {
        "title": f"Review PR #{number} at {head[:12]}",
        "description": (
            f"Review pull request #{number} of `{target.owner}/{target.repo}` "
            f"({pull.get('title', '')}) at exactly commit `{head}`. Approve or request "
            "changes in Forgejo on that commit. A review of any other commit no "
            "longer counts. A new push opens a new task."
        ),
        "projectId": target.project_id,
        "assigneeAgentId": assignee,
        "status": "todo",
        # Paperclip returns the original issue for a known key, so each head gets
        # one task however often this check runs. allowDuplicate turns off only
        # Paperclip's other match, on a recent open issue's title.
        "idempotencyKey": f"PR-{number}@{head}",
        "allowDuplicate": True,
    }


def wake(paperclip: Call, target: Target, pull: dict[str, Any], head: str) -> str:
    """Create the task for this head, or reopen it if it closed with no review."""
    assignee = reviewer(pull, target.default_reviewer)
    issue = paperclip(
        f"/api/companies/{target.company_id}/issues", task(target, pull, head, assignee)
    )
    if issue.get("projectId") != target.project_id:
        raise RuntimeError("The review task is outside the configured project.")
    if issue.get("status") not in DONE:
        return "open"
    # Patch first: a failed patch is retried, and no stray comment is left behind.
    paperclip(
        f"/api/issues/{issue['id']}",
        {"status": "todo", "assigneeAgentId": assignee},
        "PATCH",
    )
    paperclip(
        f"/api/issues/{issue['id']}/comments",
        {"body": f"Reopened: `{head}` still has no review."},
    )
    return "reopened"


def reconcile(forge: Call, paperclip: Call, target: Target) -> dict[str, str]:
    """Map each open pull request that needs a reviewer to what was done."""
    route = f"/api/v1/repos/{target.owner}/{target.repo}"
    done: dict[str, str] = {}
    for pull in pages(forge, f"{route}/pulls?state=open"):
        head = pull["head"]["sha"]
        key = f"PR-{pull['number']}@{head}"
        author = (pull.get("user") or {}).get("login", "")
        try:
            rows = pages(forge, f"{route}/pulls/{pull['number']}/reviews")
            if not reviewed(rows, head, author):
                done[key] = wake(paperclip, target, pull, head)
        except (RuntimeError, OSError, ValueError) as error:
            # One bad pull request (HTTP, network/URLError, timeout or JSON) must not
            # delay the others until the next run.
            done[key] = f"{FAILED}: {error}"
    return done


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--forgejo", required=True, help="Forgejo origin")
    parser.add_argument("--repository", required=True, help="owner/repo")
    parser.add_argument("--company", required=True)
    parser.add_argument("--project", required=True)
    parser.add_argument("--reviewer", required=True, help="default reviewer agent ID")
    args = parser.parse_args()
    owner, _, repo = args.repository.partition("/")
    target = Target(owner, repo, args.company, args.project, args.reviewer)
    # Tokens come from the environment so they never appear in a command line.
    forge = http(args.forgejo, "token " + os.environ["CAMPO_FORGEJO_TOKEN"])
    paperclip = http(
        os.environ["PAPERCLIP_API_URL"],
        "Bearer " + os.environ["PAPERCLIP_API_KEY"],
        {"X-Paperclip-Run-Id": os.environ.get("PAPERCLIP_RUN_ID", "")},
    )
    result = reconcile(forge, paperclip, target)
    json.dump(result, sys.stdout, indent=2)
    sys.stdout.write("\n")
    if any(value.startswith(FAILED) for value in result.values()):
        sys.exit(1)


if __name__ == "__main__":
    main()
