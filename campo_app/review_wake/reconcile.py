"""Drive every open pull request past review with one stateless check.

The check reads Forgejo and writes Paperclip. It keeps no state of its own: the
pull request, its reviews and the Paperclip issues it created earlier hold
everything, so a scheduled run, a lead's heartbeat or a later webhook can all
call it and get the same result.

Each open pull request head is in exactly one delivery state (see ``states``)
and the matching rule runs:

``needs-review``
    No live verdict from anyone but the author covers the head. Ensure the
    review task for the head, assigned to an eligible reviewer.
``changes-requested``
    The newest live verdict on the head asks for changes. Hand the tracker to
    the author, which wakes them, and say which review asked.
``stale-approval``
    The author holds verdicts on older commits but nothing covers the head, so
    the approval no longer reaches it. Treat the head as needing review, and
    close the task for the superseded head.
``approved``
    The newest live verdict on the head approves it. Wake the lead to land it.
    This check never merges; landing is `campo-merge`'s job and stays behind the
    owner's opt-in.
``stalled``
    A head is still waiting after ``--sla-hours`` of no Forgejo activity, so
    nudge once; after twice that, escalate to the lead once.

Comments coalesce on a marker in their body, so a task that stays blocked does
not collect one comment per run.
"""

import argparse
import json
import os
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from urllib.error import HTTPError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from campo_app.review_wake import board, routing, states

# Forgejo caps a page at 50 by default. Paging stops at the first short page.
PAGE = 50
FAILED = "failed"
# The longest a head may wait for its next action before the loop chases it.
SLA_HOURS = 24.0

Call = Callable[..., Any]


@dataclass(frozen=True)
class Target:
    """One Forgejo repository paired with one Paperclip project."""

    slug: str
    company_id: str
    project_id: str
    default_reviewer: str
    lead: str = ""
    pool: tuple[str, ...] = field(default=())
    sla_hours: float = SLA_HOURS

    @property
    def owner(self) -> str:
        """The repository owner half of the slug."""
        return self.slug.partition("/")[0]

    @property
    def repo(self) -> str:
        """The repository name half of the slug."""
        return self.slug.partition("/")[2]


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
    """Every row of a Forgejo list route, one page at a time.

    The read ends on the first empty page, the only end the server itself states:
    `limit` is a request, and Forgejo caps a page at its own `MAX_RESPONSE_ITEMS`,
    so a page shorter than the requested limit may just be clamped and must not end
    the read. CAM-82's `campo_app.clients.forgejo.paginate` states the same rule from
    the Link headers; migrating this helper onto it is follow-up work.
    """
    rows: list[dict[str, Any]] = []
    # Safety bound (~50k items) against a misbehaving server returning full pages
    # forever. Fail loudly if reached instead of silently skipping PRs; if a repository
    # legitimately exceeds this, raise the cap or follow Link headers and test it.
    for page in range(1, 1000):
        batch = forge(
            f"{path}{'&' if '?' in path else '?'}"
            + urlencode({"page": page, "limit": PAGE})
        )
        if not batch:
            return rows
        rows += batch
    raise RuntimeError(f"GET {path} exceeded 1000-page safety limit")


def reviewer(
    pull: dict[str, Any], default: str = "", pool: tuple[str, ...] = ()
) -> str:
    """The agent that should review this head, or "" when none is eligible."""
    return routing.reviewer(pull, pool, default)


def wake(paperclip: Call, target: Target, pull: dict[str, Any], head: str) -> str:
    """Create the review task for this head, or reopen it if it closed unactioned."""
    where = board.tracker(paperclip, target, pull)
    assignee = reviewer(pull, target.default_reviewer, target.pool)
    return board.ensure(paperclip, target, board.Head(pull, head, where), assignee)


def _changes_requested(
    paperclip: Call, task: board.Head, verdict: states.Verdict
) -> str:
    """Wake the author, pinned to the review that asked for the changes."""
    head = task.head
    author = board.author_agent(task.pull)
    note = (
        f"Changes requested on `{head}` by review "
        f"`{verdict.review_id}` from `{verdict.login}`. Push to the branch: the "
        "reviewer then reviews the new head."
    )
    if not author:
        # A human author cannot be woken through Paperclip, so tell the lead once.
        board.comment_once(
            paperclip, task.where["id"], note, task.stamp("changes-human")
        )
        return states.CHANGES_REQUESTED
    board.assign(paperclip, task.where, author)
    board.comment_once(paperclip, task.where["id"], note, task.stamp("changes"))
    return states.CHANGES_REQUESTED


def _check_failed(paperclip: Call, task: board.Head, verdict: states.Verdict) -> str:
    """An approved head cannot land until `campo/check` is green: wake the author."""
    author = board.author_agent(task.pull)
    note = (
        f"{verdict.reason} Push the fix: a green check on the new head lets "
        "the lead land it."
    )
    if not author:
        # A human author cannot be woken through Paperclip, so tell the lead once.
        board.comment_once(
            paperclip, task.where["id"], note, task.stamp("check-failed-human")
        )
        return states.CHECK_FAILED
    board.assign(paperclip, task.where, author)
    board.comment_once(paperclip, task.where["id"], note, task.stamp("check-failed"))
    return states.CHECK_FAILED


def _approved(
    paperclip: Call, target: Target, task: board.Head
) -> tuple[str, dict[str, Any]]:
    """Wake the lead to land an approved head. Merging stays outside this check."""
    lead = target.lead or target.default_reviewer
    if not lead or lead == board.author_agent(task.pull):
        raise RuntimeError("no eligible merger: the lead authored this pull request")
    _, landed = board.provide(paperclip, target, task, lead, purpose="land")
    return states.APPROVED, landed


def _head_task(paperclip: Call, target: Target, task: board.Head) -> str:
    """The head's own task, so a chase lands where the work is, not on the tracker."""
    want = board.key(task.number, task.head)
    for row in board.for_head(paperclip, target, task.where, task.head):
        if row.get("idempotencyKey") == want:
            return str(row["id"])
    return str(task.where["id"])


def _chase(paperclip: Call, target: Target, task: board.Head, quiet: float) -> str:
    """Chase a head that has been waiting, once per level."""
    number, head = task.number, task.head
    chased = _head_task(paperclip, target, task)
    if quiet >= states.ESCALATE:
        board.assign(paperclip, task.where, target.lead or target.default_reviewer)
        board.comment_once(
            paperclip,
            chased,
            f"`{number}` has waited {quiet:.0f} SLAs at `{head}` with no "
            "Forgejo activity. Escalated to the lead.",
            task.stamp("stall"),
        )
        return "escalated"
    board.comment_once(
        paperclip,
        chased,
        f"`{number}` has waited an SLA at `{head}` with no Forgejo activity. "
        "Still waiting on the next action.",
        task.stamp("nudge"),
    )
    return "nudge"


def _policy(target: Target) -> states.Policy:
    """The delivery policy as the pure classifier wants it."""
    return states.Policy(
        reviewer=target.default_reviewer,
        fallback=target.default_reviewer,
        lead=target.lead,
        stall_after=target.sla_hours,
    )


def route_pull(
    paperclip: Call,
    target: Target,
    pull: dict[str, Any],
    verdict: states.Verdict,
    now: datetime,
) -> str:
    """Run the rule for this head's verdict and report what was done."""
    state = verdict.state
    if state == states.DRAFT:
        # A draft is not offered for review: no tracker, no task, no comment.
        return states.DRAFT
    where = board.tracker(paperclip, target, pull)
    task = board.Head(pull, states.head_of(pull), where)
    action = state
    if state in (states.NEEDS_REVIEW, states.STALE_APPROVAL):
        assignee = routing.reviewer(pull, target.pool, target.default_reviewer)
        if not assignee:
            raise RuntimeError(
                "no eligible reviewer: every candidate authored this pull request"
            )
        action, _ = board.provide(paperclip, target, task, assignee)
    elif state == states.CHANGES_REQUESTED:
        action = _changes_requested(paperclip, task, verdict)
    elif state == states.APPROVED:
        action, _ = _approved(paperclip, target, task)
    elif state == states.CHECK_FAILED:
        action = _check_failed(paperclip, task, verdict)
    _supersede(paperclip, target, task)
    quiet = states.waited(pull, now, target.sla_hours)
    if state in states.QUIET and quiet >= 1:
        # Silence past the window is the more urgent news than the state itself:
        # the head stopped being "waiting for a review" and became a stall.
        action = _chase(paperclip, target, task, quiet)
    return action


def _supersede(paperclip: Call, target: Target, task: board.Head) -> None:
    """Close the tracker's open children for other heads.

    A head's task is found by its title carrying that head's first twelve
    characters. A collision would spare a task for one run, never close the
    wrong one, and twelve characters of a SHA is far past the point where that
    can happen by accident.
    """
    head = task.head
    for child in board.children(paperclip, target, task.where):
        if child.get("status") in states.DONE or head[:12] in str(
            child.get("title") or ""
        ):
            continue
        board.close(
            paperclip, child, f"Superseded by `{head}`.", task.stamp("superseded")
        )


def reconcile(
    forge: Call, paperclip: Call, target: Target, now: datetime | None = None
) -> dict[str, str]:
    """Map every open pull request to the delivery action taken for its head."""
    route = f"/api/v1/repos/{target.owner}/{target.repo}"
    moment = now or datetime.now(UTC)
    # Paperclip has no default review stage, so every project issue without one
    # is patched before the pulls are routed. A board that refuses the list must
    # not cost the pulls their run, so the backfill reports and stands down.
    try:
        board.backfill(paperclip, target, target.default_reviewer, target.lead)
    except (RuntimeError, OSError, ValueError) as error:
        print(f"review-wake backfill skipped: {error}", file=sys.stderr)
    done: dict[str, str] = {}
    for pull in pages(forge, f"{route}/pulls?state=open"):
        head = pull["head"]["sha"]
        key = board.key(pull["number"], head)
        try:
            rows = pages(forge, f"{route}/pulls/{pull['number']}/reviews")
            checks = pages(forge, f"{route}/commits/{head}/statuses")
            verdict = states.classify(pull, rows, checks, _policy(target), moment)
            done[key] = route_pull(paperclip, target, pull, verdict, moment)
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
    parser.add_argument("--lead", default="", help="agent that lands approved heads")
    parser.add_argument(
        "--pool", default="", help="comma-separated agent IDs to spread reviews over"
    )
    parser.add_argument(
        "--sla-hours",
        type=float,
        default=SLA_HOURS,
        help="hours a head may wait before it is chased (0 turns chasing off)",
    )
    args = parser.parse_args()
    target = Target(
        args.repository,
        args.company,
        args.project,
        args.reviewer,
        lead=args.lead,
        pool=tuple(agent.strip() for agent in args.pool.split(",") if agent.strip()),
        sla_hours=args.sla_hours,
    )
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
