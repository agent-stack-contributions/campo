"""Turn a delivery verdict into the one Paperclip write it needs.

Every write here is idempotent, because the reconciler keeps no state of its own
and may run from a timer, a webhook doorbell or a lead's heartbeat at any moment:

* each pull request gets one tracker issue and each head one task under it, both
  addressed by `idempotencyKey`, so a repeat run finds the same issue;
* a comment carries a marker for the exact task it reports, and is skipped while a
  comment with that marker is already on the issue, so a no-op run stays quiet;
* an assignment is skipped when the issue already names that agent.

So a run that finds nothing new writes nothing, and a run interrupted half way
converges on the next attempt.
"""

import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlencode

from control_plane.review_wake import policy, states

# One JSON call to Paperclip: (path, body=None, method="GET") -> parsed body.
Call = Callable[..., Any]
# Page size and safety bound for listing a company's issues.
LIMIT = 100
PAGE_BOUND = 100


def key(number: Any, head: str) -> str:
    """The idempotency key of the task for one head of one pull request."""
    return f"PR-{number}@{head}"


def author_agent(pull: dict[str, Any]) -> str:
    """The agent that authored the head, or "" when a person opened it."""
    return states.agent_of((pull.get("user") or {}).get("login", ""))


def _create(api: Call, target: Any, payload: dict[str, Any]) -> dict[str, Any]:
    issue = api(f"/api/companies/{target.company_id}/issues", payload)
    # A wake raised in the wrong project would be an invisible issue: refuse it
    # loudly instead of routing work where no board reads.
    if issue.get("projectId") != target.project_id:
        raise RuntimeError("The review task is outside the configured project.")
    return dict(issue)


def tracker(api: Call, target: Any, pull: dict[str, Any]) -> dict[str, Any]:
    """The one delivery issue for a pull request: one per PR, reused forever."""
    number = pull["number"]
    existing = find_tracker(
        api, target.company_id, target.project_id, target.slug, number
    )
    if existing is not None:
        return existing
    return _create(
        api,
        target,
        {
            "title": f"Delivery PR #{number}: {pull.get('title', '')}"[:200],
            "description": (
                f"Delivery tracker for pull request #{number} of "
                f"`{target.slug}`. One task per head; this issue is "
                "reassigned as ownership of the head moves between agents."
            ),
            "projectId": target.project_id,
            **({"assigneeAgentId": target.lead} if target.lead else {}),
            "status": "todo",
            "idempotencyKey": f"PR-{number}",
            "allowDuplicate": True,
        },
    )


@dataclass(frozen=True)
class Head:
    """Facts every head-scoped write needs: the pull request, its head, its tracker."""

    pull: dict[str, Any]
    head: str
    where: dict[str, Any]

    @property
    def number(self) -> Any:
        """The pull request's number."""
        return self.pull["number"]

    def stamp(self, marker: str) -> str:
        """The comment marker for one transition on this head."""
        return f"campo:review-wake:{key(self.number, self.head)}:{marker}"


REVIEW_CHECKLIST = (
    "\n\nBefore approving, verify:\n"
    "1. Failure modes and boundaries: check partial failures (what happens if a "
    "second write/call fails after the first succeeds?), malformed or boundary "
    "inputs (units, concurrency, quoting), and confirm tests exercise the real "
    "production path instead of masking it via mocks or env overrides.\n"
    "2. Rationale for non-obvious limits and defaults: require a short inline "
    "comment beside any new timeout, cap, default permission, regex threshold, "
    "or CLI flag stating the constraint, what breaks if exceeded, and what to "
    "test before changing it.\n"
    "3. Real-path evidence and gates: confirm `campo/check` and `campo/docs` "
    "are green and that changes to external services, containers, or endpoints "
    "include executed evidence rather than only in-process doubles.\n"
    "4. Reuse before custom code: confirm the pull request names which existing "
    "platform features or open-source libraries were checked, and request "
    "simplification if custom code reimplements an existing capability without "
    "a documented reason."
)


def provide(
    api: Call,
    target: Any,
    task: Head,
    assignee: str,
) -> tuple[str, dict[str, Any]]:
    """Ensure a head's task exists, open and assigned; report what changed.

    Returns the action a wake took -- `open` or `reopened` -- and the task, so the
    caller can report the same thing whether the task is new or already there.
    """
    number, head, where = task.number, task.head, task.where
    payload: dict[str, Any] = {
        "title": f"Review PR #{number} at {head[:12]}",
        "description": (
            f"Pull request #{number} of `{target.owner}/{target.repo}` is at commit "
            f"`{head}` and needs an independent review. Approve it, or request "
            "changes with the exact reason -- the author is woken with your review ID."
            f"{REVIEW_CHECKLIST}"
        ),
        "projectId": target.project_id,
        "parentId": where["id"],
        "assigneeAgentId": assignee,
        "status": "todo",
        "idempotencyKey": key(number, head),
        "allowDuplicate": True,
    }
    payload.update(policy.review_policy(assignee, author_agent(task.pull)))
    issue = _create(api, target, payload)
    if issue.get("status") in states.DONE:
        api(
            f"/api/issues/{issue['id']}",
            {"status": "todo", "assigneeAgentId": assignee},
            "PATCH",
        )
        comment_once(
            api,
            issue["id"],
            f"Reopened: `{head}` still needs work from this agent.",
            task.stamp("reopened"),
        )
        return "reopened", issue
    if issue.get("assigneeAgentId") != assignee:
        api(f"/api/issues/{issue['id']}", {"assigneeAgentId": assignee}, "PATCH")
    return "open", issue


def ensure(api: Call, target: Any, task: Head, assignee: str) -> str:
    """The review wake for one head, as an action name."""
    action, _ = provide(api, target, task, assignee)
    return action


def assign(api: Call, issue: dict[str, Any], agent: str) -> dict[str, Any]:
    """Point an issue at an agent, unless it already points there."""
    if not agent or issue.get("assigneeAgentId") == agent:
        return issue
    return dict(api(f"/api/issues/{issue['id']}", {"assigneeAgentId": agent}, "PATCH"))


def comment_once(api: Call, issue_id: str, body: str, mark: str) -> str:
    """Post a note once. `mark` names the transition, so a rerun stays quiet."""
    note = f"{body}\n\n<!-- {mark} -->"
    for row in api(f"/api/issues/{issue_id}/comments") or []:
        if f"<!-- {mark} -->" in str(row.get("body") or ""):
            return ""
    res = api(
        f"/api/issues/{issue_id}/comments",
        {
            "body": note,
            # Paperclip dedupes a repeated comment on its body too; the marker is
            # the human-visible half of the same promise.
            "clientRequestId": str(uuid.uuid5(uuid.NAMESPACE_URL, note)),
        },
    )
    return str(res) if not isinstance(res, str) else res


def close(api: Call, issue: dict[str, Any], body: str, mark: str) -> None:
    """Close a superseded task, saying why, exactly once."""
    api(f"/api/issues/{issue['id']}", {"status": "done"}, "PATCH")
    comment_once(api, issue["id"], body, mark)


def list_issues(
    api: Call, company_id: str, params: dict[str, Any]
) -> list[dict[str, Any]]:
    """List company issues across all pages, failing loudly if PAGE_BOUND is hit.

    Paperclip caps a single issue-list response at `LIMIT` rows, so reading one
    page silently drops issues past 100. We step `offset` by `LIMIT` until a
    short/empty page, bounded by `PAGE_BOUND` (10,000 issues) so a broken server
    that ignores `offset` cannot loop forever.
    """
    found: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for page in range(PAGE_BOUND):
        query = {**params, "limit": LIMIT}
        if page:
            query["offset"] = page * LIMIT
        path = f"/api/companies/{company_id}/issues?" + urlencode(query)
        rows = api(path) or []
        new_rows = [
            row
            for row in rows
            if str(row.get("id") or "") not in seen_ids or not row.get("id")
        ]
        for row in new_rows:
            if row.get("id"):
                seen_ids.add(str(row["id"]))
        found.extend(new_rows)
        if len(rows) < LIMIT:
            return found
        if not new_rows:
            return found
    raise RuntimeError(
        f"Paperclip issue listing exceeded {PAGE_BOUND} pages ({LIMIT * PAGE_BOUND} items)."
    )


def find_tracker(
    api: Call, company: str, project: str, slug: str, number: int
) -> dict[str, Any] | None:
    """Find the repository's tracker even when Paperclip drops idempotencyKey."""
    prefix = f"Delivery tracker for pull request #{number} of `{slug}`."
    rows = list_issues(
        api, company, {"projectId": project, "q": f"Delivery PR #{number}"}
    )
    return next(
        (
            row
            for row in rows
            if row.get("projectId") == project
            and str(row.get("description") or "").startswith(prefix)
        ),
        None,
    )


def report_merge(
    api: Call, conf: Any, pull: dict[str, Any], head: str, result: str
) -> None:
    """Record each head's merge outcome without a new task."""
    merged = result.startswith("merged")
    where = (
        tracker(api, conf, pull)
        if merged
        else find_tracker(
            api, conf.company_id, conf.project_id, conf.slug, pull["number"]
        )
    )
    if not where:
        return
    task = Head(pull, head, where)
    comment_once(
        api,
        where["id"],
        f"`campo-merge` at `{head}`: {result}.",
        task.stamp("merged" if merged else "merge-" + result),
    )
    if merged and where.get("status") not in states.DONE:
        api(f"/api/issues/{where['id']}", {"status": "done"}, "PATCH")


def children(api: Call, target: Any, where: dict[str, Any]) -> list[dict[str, Any]]:
    """The tasks under a tracker, found by parent.

    The company issue list is asked for this parent and the answer is filtered
    again here, so a server that ignores the filter still yields the right tasks.
    """
    rows = list_issues(api, target.company_id, {"parentId": where["id"]})
    return [row for row in rows if row.get("parentId") == where["id"]]


def for_head(
    api: Call, target: Any, where: dict[str, Any], head: str
) -> list[dict[str, Any]]:
    """This tracker's tasks that name one head, in any state."""
    return [
        row
        for row in children(api, target, where)
        if head[:12] in str(row.get("title") or "")
    ]


def backfill(api: Call, target: Any, reviewer: str, lead: str = "") -> list[str]:
    """Stamp the default review stage on project issues that predate the rule.

    Paperclip has no project-level default execution policy, so an issue with a
    null `executionPolicy` or missing `reviewPolicy` cannot move to `in_review`
    (422). Campo's own creation paths set both fields as they go; this closes
    the gap for issues already open. Two kinds of issue are left alone: the ones
    this reconciler created (keys `PR-*`, whose head tasks carry their own
    stage) and the ones that name no agent at all. An issue already assigned to
    the reviewer gets the lead instead, because a stage participant may not be
    the issue's own assignee or creator.
    """
    touched = []
    for row in list_issues(api, target.company_id, {"projectId": target.project_id}):
        if row.get("projectId") != target.project_id or (
            row.get("executionPolicy") and row.get("reviewPolicy")
        ):
            continue
        if str(row.get("idempotencyKey") or "").startswith("PR-"):
            continue
        assignee = str(row.get("assigneeAgentId") or "")
        who = lead if reviewer and assignee == reviewer else reviewer
        if not who:
            continue
        api(
            f"/api/issues/{row['id']}",
            policy.default_policy(who),
            "PATCH",
        )
        touched.append(str(row["id"]))
    return touched
