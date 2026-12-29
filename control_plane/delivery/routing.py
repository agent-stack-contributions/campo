"""Pick the agent that reviews one head, or say why nobody can.

An agent's own pull request is never routed to it: Paperclip refuses a review
stage whose participant is the issue's creator, and a self-review is no review.
A Git-host-requested agent wins while it is available, then the best available
member of `delivery.reviewer_pool` (see `pool.Roster`). There is no other source
of reviewers: no agent-ID list and no default agent.
"""

from typing import Any

from control_plane.delivery import board, heads, pool, recognition, states


def choose(pull: dict[str, Any], roster: pool.Roster | None) -> pool.Choice:
    """The reviewer for this head: an agent, a wait, or neither (`Choice()`)."""
    if roster is None:
        return pool.Choice()
    asked = tuple(
        states.agent_of((person or {}).get("login", ""))
        for person in (pull.get("requested_reviewers") or [])
    )
    return roster.choose(states.author_agent(pull), asked)


def wake_pending(
    paperclip: board.Call,
    target: Any,
    task: heads.Head,
    pending: tuple[str, ...],
    *,
    reviews: list[dict[str, Any]] | tuple[dict[str, Any], ...] = (),
) -> str:
    """Wake an active requested reviewer whose open request still blocks landing."""
    rows = board.for_head(paperclip, target, task.where, task.head)
    primary = next((row for row in rows if recognition.is_primary_review(row)), None)
    waiting: list[str] = []
    for agent in pending:
        why = target.roster.cooling(agent) if target.roster else ""
        if why:
            waiting.append(why)
            continue
        if (
            primary
            and primary.get("status") not in states.DONE
            and primary.get("assigneeAgentId") == agent
        ):
            return "deferred" if board.is_busy(primary, target.busy_issues) else "open"
        from control_plane.delivery import review_tasks

        reopen_note, reopen_key = review_tasks.pending_reopen(reviews, task.head, agent)
        action, _ = board.provide_requested(
            paperclip,
            target,
            task,
            agent,
            reopen_note=reopen_note,
            reopen_key=reopen_key,
            busy=target.busy_issues,
        )
        return action
    board.comment_once(
        paperclip,
        task.where["id"],
        f"Pull request approval stands on `{task.head}`, but an official review "
        "request is still open and blocks merge. Waiting until a requested "
        "reviewer is available: " + "; ".join(waiting),
        task.stamp("pending-review-wait"),
    )
    return "waiting"


def head_task(paperclip: board.Call, target: Any, task: heads.Head) -> str:
    """The head's active review task, preferring an open requested-reviewer task."""
    rows = board.for_head(paperclip, target, task.where, task.head)
    open_req = next(
        (
            row
            for row in rows
            if recognition.is_requested_review(row)
            and row.get("status") not in states.DONE
        ),
        None,
    )
    if open_req:
        return str(open_req["id"])
    primary = next((row for row in rows if recognition.is_primary_review(row)), None)
    if primary and primary.get("status") not in states.DONE:
        return str(primary["id"])
    return str(task.where["id"])
