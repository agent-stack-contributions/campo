"""Classify one pull-request head into its delivery state and the wake it needs.

Pure: the input is the facts the Git host hands over -- the pull request, its
reviews and the `campo/check` statuses on the head -- plus the delivery policy.
There is no I/O here, so the same facts always produce the same verdict and every
rule below is testable without a server. `board.py` turns a verdict into an
idempotent Paperclip write; `reconcile.py` is the only part that talks HTTP.
"""

import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any

# A live verdict on the head. COMMENT is no verdict and PENDING is an unsent draft.
VERDICTS = ("APPROVED", "REQUEST_CHANGES")
# Paperclip's only terminal issue statuses. Anything else is still open.
DONE = ("done", "cancelled")
# The status the trusted job posts on the exact head commit.
CHECK = "campo/check"
# Optional Markdown/Vale status posted alongside `campo/check` when enabled.
DOCS = "campo/docs"
# Forgejo names a managed agent's account "pc-" plus its UUID without hyphens.
ACCOUNT = re.compile(
    r"^pc-([0-9a-f]{8})([0-9a-f]{4})([0-9a-f]{4})([0-9a-f]{4})([0-9a-f]{12})$"
)

# Nothing has reviewed this head yet.
NEEDS_REVIEW = "needs-review"
# The newest live verdict on this head asked for changes.
CHANGES_REQUESTED = "changes-requested"
# Verdicts exist, but none on this head: the head moved after the reviews.
STALE_APPROVAL = "stale-approval"
# An independent approval stands on this head. Landing stays campo-merge's job.
APPROVED = "approved"
# Approved at this head, but `campo/check` failed, so it must not land.
CHECK_FAILED = "check-failed"
# Checks are still running on an unreviewed head; wait before waking a reviewer.
CHECKS_PENDING = "checks-pending"
# Distinct change-request rounds reached the cap; hand the loop to the lead.
REVIEW_ESCALATED = "review-escalated"
# A draft pull request is not offered for review.
DRAFT = "draft"
# States that only wait on other people, so silence past the window escalates.
QUIET = (
    NEEDS_REVIEW,
    STALE_APPROVAL,
    CHANGES_REQUESTED,
    CHECKS_PENDING,
    REVIEW_ESCALATED,
)
# Check states that keep an approval from landing.
CHECK_BAD = ("failure", "error")
# Quiet windows of silence that pass before the lead is told instead of the author.
ESCALATE = 2.0
# Distinct commits receiving independent REQUEST_CHANGES before escalating to the lead.
# One to three rounds cover real defects and follow-up verification; four or more
# signals scope creep, oscillation, or missing external evidence that needs a lead
# decision rather than more author/reviewer turns. Set --max-review-rounds=0 to turn off.
DEFAULT_MAX_REVIEW_ROUNDS = 4


@dataclass(frozen=True)
class Policy:
    """Who reviews, who is the fallback, and who is told when nobody moves."""

    reviewer: str
    fallback: str = ""
    lead: str = ""
    stall_after: float = 24.0
    max_review_rounds: int = DEFAULT_MAX_REVIEW_ROUNDS


@dataclass(frozen=True)
class Verdict:
    """One head's state and the facts the wake for it must carry."""

    state: str
    assignee: str = ""
    reason: str = ""
    # The Forgejo review a changes-requested wake pins the author to.
    review_id: int = 0
    # The Forgejo account that submitted that verdict.
    login: str = ""


def agent_of(login: str) -> str:
    """The agent ID behind a Forgejo account, or "" for a human account."""
    match = ACCOUNT.match(login or "")
    return "-".join(match.groups()) if match else ""


def independent(login: str, author: str, merger: str) -> bool:
    if not login or login in (author, merger):
        return False
    agent = agent_of(author)
    return not (agent and agent_of(login) == agent)


def author(pull: dict[str, Any]) -> str:
    """The Forgejo account that authored the head: an agent's, or a person's."""
    return (pull.get("user") or {}).get("login", "") or ""


def author_agent(pull: dict[str, Any]) -> str:
    """The agent that authored the head, or "" when a person opened it."""
    return agent_of(author(pull))


def head_of(pull: dict[str, Any]) -> str:
    """The commit the pull request currently points at."""
    return (pull.get("head") or {}).get("sha", "") or ""


def live(
    reviews: list[dict[str, Any]], head: str, author: str = ""
) -> list[dict[str, Any]]:
    """The reviews that record a verdict on exactly this commit.

    Forgejo marks a review stale once the head moves, so a review of an older
    commit never counts. A PENDING draft was never sent and a COMMENT is no
    verdict, so neither counts. The author's own reviews never count.
    """
    return [
        row
        for row in reviews
        if row.get("state") in VERDICTS
        and not row.get("dismissed")
        and not row.get("stale")
        and row.get("commit_id") == head
        and (row.get("user") or {}).get("login") != author
    ]


def verdict_key(row: dict[str, Any]) -> tuple[str, int]:
    """Sort key placing newer review verdicts after older ones."""
    return (str(row.get("submitted_at") or ""), int(row.get("id") or 0))


def latest_per_reviewer(
    reviews: list[dict[str, Any]], head: str, author: str = ""
) -> list[dict[str, Any]]:
    """Collapse live verdicts on this head to each reviewer's newest verdict."""
    latest: dict[str, dict[str, Any]] = {}
    for row in live(reviews, head, author):
        who = str((row.get("user") or {}).get("login") or "")
        prev = latest.get(who)
        if prev is None or verdict_key(row) > verdict_key(prev):
            latest[who] = row
    return list(latest.values())


def newest(
    reviews: list[dict[str, Any]], head: str, author: str = ""
) -> dict[str, Any]:
    """The latest live verdict on this commit, or {} when none stands."""
    rows = live(reviews, head, author)
    if not rows:
        return {}
    return max(rows, key=verdict_key)


def pending_requested_agents(
    pull: dict[str, Any],
    reviews: list[dict[str, Any]],
    *,
    head: str,
    merger: str = "campo-merge",
    inactive_reviewers: frozenset[str] | None = frozenset(),
) -> tuple[str, ...]:
    """Active independent requested reviewers who have not yet approved this head."""
    # None means the Paperclip /agents lookup failed. Fail closed so paused or
    # inactive reviewers are never woken while availability is unknown; check
    # test_pending_requested_agents_skips_paused_and_fails_closed before changing.
    if inactive_reviewers is None:
        return ()
    pr_author = author(pull)
    approved_logins = {
        str((row.get("user") or {}).get("login") or "")
        for row in latest_per_reviewer(reviews, head, pr_author)
        if row.get("state") == "APPROVED"
    }
    found: list[str] = []
    seen: set[str] = set()
    for row in pull.get("requested_reviewers") or []:
        login = str((row or {}).get("login") or "")
        agent_id = agent_of(login)
        if (
            not agent_id
            or agent_id in seen
            or login in approved_logins
            or login in inactive_reviewers
            or not independent(login, pr_author, merger)
        ):
            continue
        seen.add(agent_id)
        found.append(agent_id)
    return tuple(found)


def state(reviews: list[dict[str, Any]], head: str, author: str = "") -> str:
    """The delivery state of one commit, before the check is consulted."""
    per_reviewer = latest_per_reviewer(reviews, head, author)
    if any(row.get("state") == "REQUEST_CHANGES" for row in per_reviewer):
        return CHANGES_REQUESTED
    if any(row.get("state") == "APPROVED" for row in per_reviewer):
        return APPROVED
    # An approval that is no longer attached to this commit: the head moved after
    # the review, so the reviewer has to look again. Only an independent approval
    # counts: the author's own review and a dismissed one are no verdict at all, so
    # neither may turn a head nobody reviewed into stale-approval.
    if any(
        row.get("state") == "APPROVED"
        and not row.get("dismissed")
        and (row.get("user") or {}).get("login") != author
        for row in reviews
    ):
        return STALE_APPROVAL
    return NEEDS_REVIEW


def _latest_row(
    statuses: list[dict[str, Any]], context: str, head: str
) -> dict[str, Any]:
    rows = [
        row
        for row in statuses
        if row.get("context") == context
        and (not head or not row.get("commit_id") or row.get("commit_id") == head)
    ]
    return max(rows, key=lambda row: int(row.get("id") or 0), default={})


def _latest_status(statuses: list[dict[str, Any]], context: str, head: str) -> str:
    return str(_latest_row(statuses, context, head).get("status") or "")


def _timestamp(value: Any) -> datetime | None:
    try:
        stamp = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return stamp if stamp.tzinfo else None


def reviews_before_green(
    pull: dict[str, Any], reviews: list[dict[str, Any]], statuses: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Find live objections posted at or before a passing result."""
    head = head_of(pull)
    if not head or check(statuses, head) != "success":
        return []
    results = [
        _timestamp(_latest_row(statuses, context, head).get("created_at"))
        for context in (CHECK, DOCS)
    ]
    # Forgejo has no structured reason for a change request. Never infer
    # approval from its text: only the same reviewer can resolve it.
    return [
        row
        for row in latest_per_reviewer(reviews, head, author(pull))
        if row.get("state") == "REQUEST_CHANGES"
        and row.get("id")
        and (submitted := _timestamp(row.get("submitted_at"))) is not None
        # Forgejo reports whole seconds. On a tie, remind once rather than miss it.
        and any(result and result >= submitted for result in results)
    ]


def change_request_rounds(reviews: list[dict[str, Any]], pr_author: str = "") -> int:
    """Count distinct commits that drew an independent REQUEST_CHANGES verdict.

    Duplicate reviews on the same commit count as one round, and author
    self-reviews never count. Dismissed historical reviews still count because
    Forgejo automatically dismisses prior change requests when a new commit is
    pushed; active-blocker checks in `live()` and `state()` still exclude them,
    and `classify()` only escalates when the current head is `changes-requested`.
    """
    return len(
        {
            str(row.get("commit_id") or "")
            for row in reviews
            if row.get("state") == "REQUEST_CHANGES"
            and row.get("commit_id")
            and (row.get("user") or {}).get("login") != pr_author
        }
    )


def _failed_check(statuses: list[dict[str, Any]], head: str) -> str:
    if (
        _latest_status(statuses, CHECK, head) == "success"
        and _latest_status(statuses, DOCS, head) in CHECK_BAD
    ):
        return DOCS
    return CHECK


def checks_pending(statuses: list[dict[str, Any]], head: str = "") -> bool:
    """Whether CI is still running on `head`, before any verdict wakes a reviewer.

    Empty statuses return False so repositories without CI proceed immediately.
    When `campo/check` has not posted yet, pending/running workflow-job contexts
    on the same commit still hold review until checks finish.
    """
    combined = check(statuses, head)
    if combined == "pending":
        return True
    if combined == "success" or combined in CHECK_BAD:
        return False
    return any(
        str(row.get("status") or "") in ("pending", "running")
        for row in _latest_by_context(statuses, head).values()
    )


# Prefix emitted by Forgejo's check workflow jobs before posting `campo/check`.
CHECK_JOB_PREFIX = "Campo check / "


def _latest_by_context(
    statuses: list[dict[str, Any]], head: str
) -> dict[str, dict[str, Any]]:
    latest: dict[str, dict[str, Any]] = {}
    for row in statuses:
        if head and row.get("commit_id") and row.get("commit_id") != head:
            continue
        ctx = str(row.get("context") or "")
        if not ctx:
            continue
        prev = latest.get(ctx)
        if prev is None or int(row.get("id") or 0) >= int(prev.get("id") or 0):
            latest[ctx] = row
    return latest


def pending_draft_review_id(
    reviews: list[dict[str, Any]], head: str, assignee: str
) -> int:
    """Return the newest unsent PENDING draft review ID left by `assignee` on `head`."""
    if not head or not assignee:
        return 0
    drafts = [
        int(row.get("id") or 0)
        for row in reviews
        if row.get("state") == "PENDING"
        and not row.get("dismissed")
        and row.get("commit_id") == head
        and agent_of(str((row.get("user") or {}).get("login") or "")) == assignee
        and int(row.get("id") or 0) > 0
    ]
    return max(drafts, default=0)


def check(statuses: list[dict[str, Any]], head: str = "") -> str:
    """The combined `campo/check` (and optional `campo/docs`) state on this commit.

    When `actions.docs_check` is enabled and `campo/docs` reports a non-success
    state (`pending`, `failure`, or `error`), an otherwise green `campo/check`
    yields to it so Markdown/Vale checks finish and pass before landing. When
    `campo/docs` is absent, `campo/check` governs on its own; if an earlier
    `Campo check / ` workflow job failed before `campo/check` was posted, report
    that failure so the pull request does not stay stuck in `checks-pending`.
    """
    primary = _latest_status(statuses, CHECK, head)
    if primary == "":
        # Forgejo skips the status-posting job (`pending | Blocked by required
        # conditions`) when an earlier `Campo check / ` job fails, leaving
        # `campo/check` absent indefinitely. Restricting fallback to this prefix
        # avoids letting unrelated third-party statuses block review.
        for ctx, row in _latest_by_context(statuses, head).items():
            status = str(row.get("status") or "")
            if ctx.startswith(CHECK_JOB_PREFIX) and status in CHECK_BAD:
                return status
        return ""
    if primary != "success":
        return primary
    docs = _latest_status(statuses, DOCS, head)
    if docs and docs != "success":
        return docs
    return primary


def quiet_hours(pull: dict[str, Any], now: datetime) -> float:
    """Hours since the pull request last moved, from its own clocks."""
    stamps = [pull.get("updated_at"), pull.get("created_at")]
    latest = max((str(stamp) for stamp in stamps if stamp), default="")
    if not latest:
        return 0.0
    moment = datetime.fromisoformat(latest.replace("Z", "+00:00"))
    return max(0.0, (now - moment).total_seconds() / 3600.0)


def waited(pull: dict[str, Any], now: datetime, hours: float) -> float:
    """Whole quiet windows a head has waited; 0 turns chasing off entirely."""
    if hours <= 0:
        return 0.0
    return quiet_hours(pull, now) / hours


def classify(
    pull: dict[str, Any],
    reviews: list[dict[str, Any]],
    statuses: list[dict[str, Any]],
    policy: Policy,
    now: datetime,
) -> Verdict:
    """The delivery state of one pull request head and who is woken for it."""
    if pull.get("draft"):
        return Verdict(DRAFT, reason="A draft pull request is not offered for review.")
    head = head_of(pull)
    login = author(pull)
    per_reviewer = latest_per_reviewer(reviews, head, login)
    changes = [row for row in per_reviewer if row.get("state") == "REQUEST_CHANGES"]
    where = state(reviews, head, login)
    if where == CHANGES_REQUESTED and changes:
        verdict = max(changes, key=verdict_key)
        who = (verdict.get("user") or {}).get("login", "")
        rounds = change_request_rounds(reviews, login)
        if policy.max_review_rounds > 0 and rounds >= policy.max_review_rounds:
            return Verdict(
                REVIEW_ESCALATED,
                policy.lead,
                f"Review loop reached {rounds} change-request rounds "
                f"(limit {policy.max_review_rounds}); review {verdict.get('id')} "
                f"by {who} asked for changes at {head}.",
                int(verdict.get("id") or 0),
                login=who,
            )
        return Verdict(
            CHANGES_REQUESTED,
            author_agent(pull) or policy.lead,
            f"Review {verdict.get('id')} by {who} asked for changes at {head}.",
            int(verdict.get("id") or 0),
            login=who,
        )
    if where == APPROVED:
        # The check gates landing, never the verdict: campo-merge still waits for
        # green on the exact head, so a running check is not a reason to skip the
        # wake. A failed check is: the author has to fix the commit first.
        # Landing itself stays campo-merge's job; the wake only tells the lead it
        # may, so it names the lead as the merger the task went to.
        if check(statuses, head) in CHECK_BAD:
            failed = _failed_check(statuses, head)
            return Verdict(
                CHECK_FAILED,
                author_agent(pull),
                f"`{failed}` failed on {head}, so the approval cannot land.",
            )
        return Verdict(APPROVED, reason=f"An independent approval stands on {head}.")
    # On unreviewed heads, wait for running checks and route failures straight to
    # the author so reviewers do not spend a turn requesting changes on pending or
    # red CI before inspecting the diff.
    if check(statuses, head) in CHECK_BAD:
        failed = _failed_check(statuses, head)
        return Verdict(
            CHECK_FAILED,
            author_agent(pull),
            f"`{failed}` failed on {head}, so review waits for a green check.",
        )
    if checks_pending(statuses, head):
        return Verdict(
            CHECKS_PENDING,
            reason=f"Checks are still running on {head}; review waits until they settle.",
        )
    if where == STALE_APPROVAL:
        return Verdict(
            STALE_APPROVAL,
            reason=f"No live verdict covers {head}: every approval predates it.",
        )
    return Verdict(NEEDS_REVIEW, reason=f"No review stands on {head}.")
