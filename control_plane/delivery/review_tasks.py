"""Create Paperclip issues and remind reviewers when checks pass."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from control_plane.clients.paperclip import Call
from control_plane.delivery import guards, policy, states
from control_plane.delivery.heads import Head, author_agent, key

if TYPE_CHECKING:
    from control_plane.delivery.merge import Facts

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
    "a documented reason.\n"
    "5. Converge without scope creep: list every blocking finding in one pass "
    "instead of holding issues back across commits. On a re-review, check the "
    "requested fixes and any regression they introduced; file unrelated or "
    "pre-existing hardening ideas as follow-up issues instead of blocking merge. "
    "If the only remaining blocker is external evidence the author cannot run "
    "here, state it once and ask the lead to arrange it instead of requesting "
    "changes on unrelated formatting or rebase commits.\n"
    'Submit Forgejo reviews with `"event": "APPROVED"` (with a trailing `D`, '
    'not `"APPROVE"`) or `"REQUEST_CHANGES"` so they do not stay as unsent '
    "`PENDING` drafts."
)


def pending_reopen(
    reviews: list[dict[str, Any]] | tuple[dict[str, Any], ...],
    head: str,
    assignee: str,
) -> tuple[str, str]:
    """Return reopen note and per-draft stamp key when a PENDING draft exists."""
    review_id = states.pending_draft_review_id(list(reviews), head, assignee)
    if not review_id:
        return "", ""
    note = (
        f"Reopened: your Forgejo review `{review_id}` on `{head}` is still an "
        "unsubmitted `PENDING` draft. Submit it with "
        f"`POST .../reviews/{review_id}` and "
        '`{"event": "APPROVED", "body": "..."}` (or `"REQUEST_CHANGES"`, '
        'not `"APPROVE"`), or delete the draft before posting a submitted review.'
    )
    return note, f"reopened-draft-{review_id}"


def pending_reopen_note(
    reviews: list[dict[str, Any]] | tuple[dict[str, Any], ...],
    head: str,
    assignee: str,
) -> str:
    """Build explicit reopen guidance when the reviewer left a PENDING draft."""
    return pending_reopen(reviews, head, assignee)[0]


def create_issue(api: Call, target: Any, payload: dict[str, Any]) -> dict[str, Any]:
    issue = api(f"/api/companies/{target.company_id}/issues", payload)
    # A wake raised in the wrong project would be an invisible issue: refuse it
    # loudly instead of routing work where no board reads.
    if issue.get("projectId") != target.project_id:
        raise RuntimeError("The review task is outside the configured project.")
    return dict(issue)


def create_review(  # noqa: PLR0913 -- shared helper for review task creation
    api: Call,
    target: Any,
    task: Head,
    assignee: str,
    *,
    idempotency_key: str,
    description: str,
) -> dict[str, Any]:
    number, head, where = task.number, task.head, task.where
    # Capture the opening before appending GitHub-specific guidance so legacy
    # child matching still recognizes review tasks created before this text.
    opening = description.removesuffix(REVIEW_CHECKLIST)
    if target.landing.kind == "github":
        description = description.replace(
            "`campo/check` and `campo/docs`", "the required GitHub checks"
        ) + (
            "\n\nUse `gh pr review` from the separate reviewer profile with its "
            "own restricted GitHub identity, never the author's credentials. "
            "Verify the head before submitting. Peer review does not replace "
            "code-owner approval."
        )
    payload: dict[str, Any] = {
        "title": f"Review PR #{number} at {head[:12]}",
        "description": description,
        "projectId": target.project_id,
        "parentId": where["id"],
        "assigneeAgentId": assignee,
        "status": "todo",
        # Paperclip deduplicates idempotencyKey company-wide across projects
        # rather than per projectId, so include the repository slug.
        "idempotencyKey": f"{target.slug}:{idempotency_key}",
        "allowDuplicate": True,
    }
    # Pre-create child matching prevents duplicating legacy review tasks created
    # before repository slug scoping (whose unprefixed idempotencyKey no longer
    # matches). Paperclip hides keys and may truncate the checklist, so match on
    # the opening (repo, full head, review kind, and reminder review ID).
    # Requested-reviewer tasks (`:req:`) also check assigneeAgentId because
    # their opening text does not identify the reviewer.
    for child in task.children:
        if (
            child.get("projectId") == target.project_id
            and child.get("title") == payload["title"]
            and str(child.get("description") or "").startswith(opening)
            and (
                ":req:" not in idempotency_key
                or child.get("assigneeAgentId") == assignee
            )
        ):
            return child
    payload.update(policy.review_policy(assignee, author_agent(task.pull)))
    return create_issue(api, target, payload)


def reopen(  # noqa: PLR0913 -- same context as create_review plus the closed issue
    api: Call,
    target: Any,
    task: Head,
    issue_id: str,
    assignee: str,
    *,
    reopen_note: str = "",
    reopen_key: str = "reopened",
    busy: frozenset[str] | None,
) -> str:
    """Give each reviewer one retry, then tell the lead instead of waking them again."""
    from control_plane.delivery import board

    path = f"/api/issues/{issue_id}"
    # List rows can truncate the description. Save the marker with the status:
    # a failed PATCH spends no retry, and a lost comment cannot buy another.
    current = api(path)
    if current.get("status") not in states.DONE:
        return "open"
    description = str(current.get("description") or "")
    mark = task.stamp(f"{reopen_key or 'reopened'}:{issue_id}:{assignee}")
    marker = f"<!-- {mark} -->"
    if marker in description:
        updated = board.assign(api, task.where, target.lead, busy=busy)
        if target.lead and updated.get("assigneeAgentId") != target.lead:
            return "deferred"
        board.comment_once(
            api,
            task.where["id"],
            f"`{task.head}` is waiting for a verdict from `{assignee}`. Review task "
            f"`{issue_id}` closed again without one. Check the review request or "
            "choose another independent reviewer.",
            task.stamp(f"no-verdict:{issue_id}:{assignee}"),
        )
        return "waiting"
    if not guards.idle(api, current, "reopen", busy):
        return "deferred"
    api(
        path,
        {
            "status": "todo",
            # Clear any prior review stage instead of stamping a self-review
            # stage for the assignee so a done PATCH closes directly instead
            # of bouncing into in_review.
            "executionPolicy": None,
            "assigneeAgentId": assignee,
            "description": f"{description}\n\n{marker}" if description else marker,
        },
        "PATCH",
    )
    board.comment_once(
        api,
        issue_id,
        reopen_note or f"Reopened: `{task.head}` still needs work from this agent.",
        mark,
    )
    return "reopened"


def _ask_again(
    api: Call, target: Any, task: Head, assignee: str, review_id: int
) -> None:
    # Unlike a first review, this reminder must stay closed if the reviewer
    # confirms the original objection without posting a new verdict.
    create_review(
        api,
        target,
        task,
        assignee,
        idempotency_key=f"{key(task.number, task.head)}:green:{review_id}",
        description=(
            f"Pull request #{task.number} of `{target.owner}/{target.repo}` is at commit "
            f"`{task.head}` and needs another review. Checks now pass. Revisit review "
            f"#{review_id}. Recheck this commit and all findings. Your request for "
            "changes still stands unless you approve this commit."
            f"{REVIEW_CHECKLIST}"
        ),
    )


def remind_reviewers(paperclip: Call, target: Any, task: Head, facts: Facts) -> None:
    if facts.inactive_reviewers is None:
        return
    for row in states.reviews_before_green(task.pull, facts.reviews, facts.statuses):
        login = (row.get("user") or {}).get("login") or ""
        agent = states.agent_of(login)
        if not agent or login in facts.inactive_reviewers:
            continue
        if target.roster and target.roster.cooling(agent):
            continue
        _ask_again(paperclip, target, task, agent, int(row["id"]))


def escalate_review_rounds(  # noqa: PLR0913 -- mirrors reconcile helpers
    paperclip: Call,
    target: Any,
    task: Head,
    verdict: states.Verdict,
    rounds: int,
    *,
    lead: str,
    deferred: str,
) -> str:
    """Escalate a pull request that reached the change-request round limit."""
    from control_plane.delivery import board

    if lead:
        updated = board.assign(paperclip, task.where, lead, busy=target.busy_issues)
        if updated.get("assigneeAgentId") != lead:
            return deferred
    board.comment_once(
        paperclip,
        task.where["id"],
        f"Pull request #{task.number} reached {rounds} distinct change-request "
        f"rounds (limit {target.max_review_rounds}) at `{task.head}` "
        f"(latest review `{verdict.review_id}` from `{verdict.login}`). "
        "Automatic author/reviewer ping-pong is paused. Lead: decide how to "
        "converge — cut scope, file follow-up issues for non-blocking hardening, "
        "arrange external operator evidence if needed, or move the pull request "
        "to draft.",
        task.stamp("review-rounds"),
    )
    return states.REVIEW_ESCALATED


def _author_cooling(  # noqa: PLR0913 -- one wait comment's parts
    paperclip: Call,
    roster: Any,
    task: Head,
    author: str,
    note: str,
    mark: str,
) -> bool:
    """Hold the head while its author is cooling: the fix is that identity's."""
    from control_plane.delivery import board

    why = roster.cooling(author) if roster else ""
    if not why:
        return False
    board.comment_once(
        paperclip,
        task.where["id"],
        f"{note}\n\nThe author is not available ({why}). Nobody is woken: the "
        "fix stays with that identity and resumes when it is available.",
        task.stamp(mark),
    )
    return True


def _wake_author(  # noqa: PLR0913 -- shared author wake helper
    paperclip: Call,
    task: Head,
    note: str,
    result: str,
    prefix: str,
    roster: Any = None,
    busy: frozenset[str] | None = frozenset(),
    *,
    waiting: str = "waiting",
    deferred: str = "deferred",
) -> str:
    from control_plane.delivery import board

    author = author_agent(task.pull)
    if not author:
        board.comment_once(
            paperclip, task.where["id"], note, task.stamp(f"{prefix}-human")
        )
        return result
    if _author_cooling(paperclip, roster, task, author, note, f"{prefix}-wait"):
        return waiting
    updated = board.assign(paperclip, task.where, author, busy=busy)
    if updated.get("assigneeAgentId") != author:
        return deferred
    board.comment_once(paperclip, task.where["id"], note, task.stamp(prefix))
    return result


def dispatch(  # noqa: PLR0913 -- single route_pull handoff
    paperclip: Call,
    target: Any,
    task: Head,
    verdict: states.Verdict,
    facts: Facts,
    *,
    review_fn: Any,
    wake_pending_fn: Any,
    lead: str,
    waiting: str,
    deferred: str,
) -> tuple[str, tuple[str, ...]]:
    """Apply the non-draft delivery verdict and return (action, pending_reviewers)."""
    state = verdict.state
    pending: tuple[str, ...] = ()
    if state in (states.NEEDS_REVIEW, states.STALE_APPROVAL):
        return review_fn(paperclip, target, task), pending
    if state == states.APPROVED:
        pending = states.pending_requested_agents(
            task.pull,
            facts.reviews,
            head=task.head,
            inactive_reviewers=facts.inactive_reviewers,
        )
        if pending:
            return wake_pending_fn(paperclip, target, task, pending), pending
        return state, pending
    if state == states.CHANGES_REQUESTED:
        note = (
            f"Changes requested on `{task.head}` by review `{verdict.review_id}` from "
            f"`{verdict.login}`. Push any fixes to the branch: the reviewer then "
            "reviews the new head."
        )
        action = _wake_author(
            paperclip,
            task,
            note,
            states.CHANGES_REQUESTED,
            "changes",
            target.roster,
            target.busy_issues,
            waiting=waiting,
            deferred=deferred,
        )
        remind_reviewers(paperclip, target, task, facts)
        return action, pending
    if state == states.REVIEW_ESCALATED:
        rounds = states.change_request_rounds(facts.reviews, states.author(task.pull))
        return (
            escalate_review_rounds(
                paperclip, target, task, verdict, rounds, lead=lead, deferred=deferred
            ),
            pending,
        )
    if state == states.CHECK_FAILED:
        note = (
            f"{verdict.reason} Push the fix: a green check on the new head lets "
            "delivery continue."
        )
        return (
            _wake_author(
                paperclip,
                task,
                note,
                states.CHECK_FAILED,
                "check-failed",
                target.roster,
                target.busy_issues,
                waiting=waiting,
                deferred=deferred,
            ),
            pending,
        )
    return state, pending
