"""Turn a delivery verdict into the one Paperclip write it needs.

Every write here is idempotent, because the reconciler keeps no state of its own
and may run from a timer, a webhook doorbell or a lead's heartbeat at any moment:

* each pull request gets one tracker issue and each head one task under it,
  created with an `idempotencyKey` and recognized afterwards by the tracker
  description, review description phrase and parent link, so a repeat run finds
  the same issue even though Paperclip drops `idempotencyKey` from reads;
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

from control_plane.delivery import policy, states

# One JSON call to Paperclip: (path, body=None, method="GET") -> parsed body.
Call = Callable[..., Any]
# Page size and safety bound for listing a company's issues.
LIMIT = 100
PAGE_BOUND = 100
# Marks every delivery tracker's description. Paperclip's issue API drops
# idempotencyKey from list and read responses, so this prefix (and the tracker
# parent link) is how Campo recognizes its own issues later.
TRACKER_PREFIX = "Delivery tracker for pull request #"
REVIEW_TITLE_PREFIX = "Review PR #"
# Phrases that open every review task description Campo creates. Paperclip's
# issue list truncates descriptions from the tail and drops `idempotencyKey`,
# while these phrases sit right after the pull request number and head at the
# start, so they survive on every real issue row.
PRIMARY_REVIEW_PHRASE = "needs an independent review"
REQUESTED_REVIEW_PHRASE = "already has an independent approval"


def is_tracker(row: dict[str, Any]) -> bool:
    """Whether an issue row is a delivery tracker Campo created (Paperclip drops idempotencyKey)."""
    return str(row.get("description") or "").startswith(TRACKER_PREFIX)


def is_primary_review(row: dict[str, Any]) -> bool:
    """Whether an issue row is the head's ordinary review task."""
    text = str(row.get("description") or "")
    return PRIMARY_REVIEW_PHRASE in text and REQUESTED_REVIEW_PHRASE not in text


def is_requested_review(row: dict[str, Any]) -> bool:
    """Whether an issue row is the extra task for a still-requested reviewer."""
    return REQUESTED_REVIEW_PHRASE in str(row.get("description") or "")


def is_review_task(row: dict[str, Any]) -> bool:
    """Whether an issue row is any review task Campo created (primary or requested)."""
    return is_primary_review(row) or is_requested_review(row)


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
                f"{TRACKER_PREFIX}{number} of "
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
        return f"campo:delivery:{key(self.number, self.head)}:{marker}"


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


# Paperclip agent `status` and `lifecycleState` values (from
# GET /api/companies/{id}/agents) that cannot respond to review requests.
# Transitional lifecycle states (`pausing`, `terminating`, `cleaning_up`) are
# treated as inactive because Paperclip does not wake agents leaving `ready`.
# If Paperclip renames these fields or values, merges can stall on retired
# reviewers or count paused ones as active; check Paperclip's agent schema
# before changing.
INACTIVE_AGENT_STATUSES = ("paused", "terminated")
INACTIVE_LIFECYCLE_STATES = (
    "paused",
    "pausing",
    "terminated",
    "terminating",
    "cleaning_up",
)


def inactive_logins(api: Call, company_id: str) -> frozenset[str] | None:
    """Forgejo logins for paused/terminated agents, or `None` if unknown (CAM-601).

    Returns `None` on transport errors, non-list responses, or any row that is
    not a dict with an `id`, so malformed payloads fail closed instead of
    treating an unidentified paused reviewer as active.
    """
    try:
        rows = api(f"/api/companies/{company_id}/agents")
    except (KeyError, RuntimeError, OSError, ValueError):
        return None
    if not isinstance(rows, list):
        return None
    found: set[str] = set()
    for row in rows:
        if not isinstance(row, dict) or not row.get("id"):
            return None
        if (
            row.get("status") in INACTIVE_AGENT_STATUSES
            or row.get("lifecycleState") in INACTIVE_LIFECYCLE_STATES
        ):
            found.add("pc-" + str(row["id"]).replace("-", "").lower())
    return frozenset(found)


def busy_issues(api: Call, company_id: str) -> frozenset[str] | None:
    """Issue IDs with a `running` Paperclip execution, or `None` if unknown.

    Only `status == "running"` blocks reassignment: queued runs have not spent
    tokens yet and deferring on them would stall handoffs. Paperclip records
    the target issue across `issueId`, `nativeIssueId`, or
    `contextSnapshot.issueId` depending on wake source; verify Paperclip's
    `/live-runs` schema before changing those keys or status value. Returns
    `None` on errors, non-list responses, or non-dict rows so delivery defers
    instead of cancelling an in-flight turn (CAM-587).
    """
    try:
        rows = api(f"/api/companies/{company_id}/live-runs")
    except (KeyError, RuntimeError, OSError, ValueError):
        return None
    if not isinstance(rows, list):
        return None
    found: set[str] = set()
    for row in rows:
        if not isinstance(row, dict):
            return None
        if row.get("status") != "running":
            continue
        ctx = row.get("contextSnapshot")
        ctx_issue = ctx.get("issueId") if isinstance(ctx, dict) else None
        for candidate in (row.get("issueId"), row.get("nativeIssueId"), ctx_issue):
            if candidate:
                found.add(str(candidate))
    return frozenset(found)


def is_busy(issue: dict[str, Any], busy: frozenset[str] | None = frozenset()) -> bool:
    """Whether reassigning this issue now could interrupt an active turn."""
    if busy is None:
        return True
    issue_id = str(issue.get("id") or "")
    return bool(issue.get("activeRun")) or (bool(issue_id) and issue_id in busy)


def _ensure_review_task(  # noqa: PLR0913 -- shared helper for review task creation
    api: Call,
    target: Any,
    task: Head,
    assignee: str,
    *,
    idempotency_key: str,
    description: str,
    busy: frozenset[str] | None = frozenset(),
) -> tuple[str, dict[str, Any]]:
    number, head, where = task.number, task.head, task.where
    payload: dict[str, Any] = {
        "title": f"Review PR #{number} at {head[:12]}",
        "description": description,
        "projectId": target.project_id,
        "parentId": where["id"],
        "assigneeAgentId": assignee,
        "status": "todo",
        "idempotencyKey": idempotency_key,
        "allowDuplicate": True,
    }
    payload.update(policy.review_policy(assignee, author_agent(task.pull)))
    issue = _create(api, target, payload)
    if issue.get("status") in states.DONE:
        if issue.get("assigneeAgentId") != assignee and is_busy(issue, busy):
            return "deferred", issue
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
        # Defer reassignment while a turn is running so Paperclip does not cancel
        # work in flight and waste tokens on a restart (CAM-587).
        if is_busy(issue, busy):
            return "deferred", issue
        api(f"/api/issues/{issue['id']}", {"assigneeAgentId": assignee}, "PATCH")
    return "open", issue


def provide(
    api: Call,
    target: Any,
    task: Head,
    assignee: str,
    *,
    busy: frozenset[str] | None = frozenset(),
) -> tuple[str, dict[str, Any]]:
    """Ensure a head's task exists, open and assigned; report what changed.

    Returns the action a wake took -- `open`, `reopened`, or `deferred` -- and
    the task, so the caller can report the same thing whether the task is new
    or already there.
    """
    number, head = task.number, task.head
    return _ensure_review_task(
        api,
        target,
        task,
        assignee,
        idempotency_key=key(number, head),
        description=(
            f"Pull request #{number} of `{target.owner}/{target.repo}` is at commit "
            f"`{head}` and needs an independent review. Approve it, or request "
            "changes with the exact reason -- the author is woken with your review ID."
            f"{REVIEW_CHECKLIST}"
        ),
        busy=busy,
    )


def provide_requested(
    api: Call,
    target: Any,
    task: Head,
    assignee: str,
    *,
    busy: frozenset[str] | None = frozenset(),
) -> tuple[str, dict[str, Any]]:
    """Ensure a dedicated review task for a still-requested reviewer on an approved head.

    Uses a per-reviewer idempotency key so the approving reviewer's completed
    task stays untouched while the open Forgejo review request still blocks merge.
    """
    number, head = task.number, task.head
    return _ensure_review_task(
        api,
        target,
        task,
        assignee,
        idempotency_key=f"{key(number, head)}:req:{assignee}",
        description=(
            f"Pull request #{number} of `{target.owner}/{target.repo}` is at commit "
            f"`{head}` and already has an independent approval, but your official "
            "Forgejo review request is still open and blocks merge. Approve this "
            "exact commit, or request changes with the exact reason."
            f"{REVIEW_CHECKLIST}"
        ),
        busy=busy,
    )


def ensure(api: Call, target: Any, task: Head, assignee: str) -> str:
    """The review wake for one head, as an action name."""
    action, _ = provide(api, target, task, assignee)
    return action


def assign(
    api: Call,
    issue: dict[str, Any],
    agent: str,
    *,
    busy: frozenset[str] | None = frozenset(),
) -> dict[str, Any]:
    """Point an issue at an agent unless it already points there or is busy."""
    if not agent or issue.get("assigneeAgentId") == agent:
        return issue
    # Defer reassignment while a turn is running so Paperclip does not cancel
    # work in flight and waste tokens on a restart (CAM-587).
    if is_busy(issue, busy):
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


def finish(api: Call, issue: dict[str, Any]) -> dict[str, Any]:
    """Close a terminal task, clearing a pending review stage only if Paperclip keeps it open.

    An issue carrying a review stage is moved to `in_review` by Paperclip when a
    client asks for `done` while the stage is pending (and `canAutoSkipPendingStage`
    does not apply to Campo trackers). Sending `executionPolicy: null` with the
    status removes that stage for this one finished issue; it never touches the
    review stages on ordinary work. A board-actor caller may close the issue on
    the first PATCH without this fallback.
    """
    if issue.get("status") in states.DONE:
        return issue
    url = f"/api/issues/{issue['id']}"
    updated = api(url, {"status": "done"}, "PATCH")
    if isinstance(updated, dict) and updated.get("status") in states.DONE:
        return updated
    # Clearing the stage on an issue that is already `in_review` and has a
    # return assignee parks it back in `in_progress`; a final `done` settles it.
    for _ in range(2):
        updated = api(url, {"status": "done", "executionPolicy": None}, "PATCH")
        if isinstance(updated, dict) and updated.get("status") in states.DONE:
            return updated
    raise RuntimeError(
        f"Paperclip did not close issue {issue['id']} after its review stage was cleared."
    )


def close(api: Call, issue: dict[str, Any], body: str, mark: str) -> None:
    """Close a superseded task, saying why, exactly once."""
    finish(api, issue)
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
    prefix = f"{TRACKER_PREFIX}{number} of `{slug}`."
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
    if merged:
        finish(api, where)
        for child in children(api, conf, where):
            if str(child.get("title") or "").startswith(REVIEW_TITLE_PREFIX):
                finish(api, child)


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
    """Stamp the default review stage on open project issues that lack one.

    Paperclip has no project-level default execution policy, so an issue with a
    null `executionPolicy` or missing `reviewPolicy` cannot move to `in_review`
    (422). Campo's own creation paths set both fields as they go; this closes
    the gap for issues already open. Three kinds of issue are left alone: delivery
    trackers and their review children (the review children carry their own
    stage, while a tracker must stay stage-free so the merger can close it;
    `is_tracker`, `is_review_task` and the parent link recognize them because
    Paperclip drops `idempotencyKey` from issue list and read responses), the
    ones that name no agent at all, and the ones already in review, whose
    reviewer is the assignee by design. An issue already
    assigned to the reviewer gets the lead instead, because a stage participant
    may not be the issue's own assignee or creator.

    Paperclip's issue list always returns `executionPolicy: null`, whatever the
    issue holds. Trusting it rewrote every project issue on every run and added
    about 250,000 activity rows a day, so each open issue is read on its own.
    That costs one small read per open issue; closed ones are never read.
    """
    touched = []
    rows = list_issues(api, target.company_id, {"projectId": target.project_id})
    trackers = {str(row.get("id")) for row in rows if is_tracker(row)}
    for row in rows:
        if row.get("projectId") != target.project_id or row.get("status") in (
            *states.DONE,
            "in_review",
        ):
            continue
        if (
            is_tracker(row)
            or is_review_task(row)
            or str(row.get("parentId") or "") in trackers
        ):
            continue
        assignee = str(row.get("assigneeAgentId") or "")
        who = lead if reviewer and assignee == reviewer else reviewer
        if not who or who == assignee:
            continue
        path = f"/api/issues/{row['id']}"
        missing = policy.missing_policy(api(path), who)
        if not missing:
            continue
        api(path, missing, "PATCH")
        touched.append(str(row["id"]))
    return touched
