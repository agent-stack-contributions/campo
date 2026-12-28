"""Create Paperclip issues and remind reviewers when checks pass."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from control_plane.clients.paperclip import Call
from control_plane.delivery import policy, states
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
    "a documented reason."
)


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
    return create_issue(api, target, payload)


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
