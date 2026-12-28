"""Drive every open pull request past review with one stateless check.

The check reads the Git host through `GitProvider` and writes Paperclip. It keeps no
state of its own: the pull request, its reviews and the Paperclip issues it created
earlier hold everything, so a scheduled run, a lead's heartbeat or a later webhook
can all call it and get the same result.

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
    The newest live verdict on the head approves it. Report who lands it on the tracker.
    This check never merges; landing is `campo-merge`'s job and stays behind the
    owner's opt-in.
``stalled``
    A head is still waiting after ``--sla-hours`` of no Git host activity, so
    nudge once; after twice that, escalate to the lead once.

Comments coalesce on a marker in their body, so a task that stays blocked does
not collect one comment per run.
"""

import argparse
import json
import sys
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from control_plane.clients.paperclip import Call as Call
from control_plane.clients.paperclip import paperclip_from_env as paperclip_from_env
from control_plane.delivery import (
    board,
    heads,
    hold,
    landing,
    merge,
    pool,
    review_tasks,
    routing,
    states,
)
from control_plane.delivery.landing import Mode as LandingMode
from control_plane.git_provider import (
    GitProvider,
    provider_from_cli,
    supported_providers,
)
from control_plane.identity_score import FILENAME
from control_plane.routing import router

FAILED = "failed"
# The action reported when the agent that must act is cooling: nothing was woken.
WAITING = "waiting"
# The action reported when a routine reassignment waits for a running turn to end.
DEFERRED = "deferred"
# The longest a head may wait for its next action before the loop chases it.
SLA_HOURS = 24.0


@dataclass(frozen=True)
class Target:  # pylint: disable=too-many-instance-attributes
    """One Git repository paired with one Paperclip project."""

    slug: str
    company_id: str
    project_id: str
    reviewer_pool: str
    lead: str = ""
    sla_hours: float = SLA_HOURS
    # Built once per pass from Paperclip (`pool.build`); never configured.
    roster: pool.Roster | None = field(default=None, compare=False)
    # Issue IDs with a running turn, or None when `/live-runs` failed (defer).
    busy_issues: frozenset[str] | None = field(default_factory=frozenset, compare=False)
    landing: LandingMode = field(default_factory=LandingMode)

    @property
    def owner(self) -> str:
        """The repository owner half of the slug."""
        return self.slug.partition("/")[0]

    @property
    def repo(self) -> str:
        """The repository name half of the slug."""
        return self.slug.partition("/")[2]


def reviewer(pull: dict[str, Any], target: Target) -> str:
    """The agent that should review this head, or "" when none can now."""
    return routing.choose(pull, target.roster).agent


def _lead(target: Target) -> str:
    """The configured lead, or the best reviewer, for stalled heads."""
    if target.lead:
        return target.lead
    roster = target.roster
    return roster.ranked[0] if roster and roster.ranked else ""


def wake(paperclip: Call, target: Target, pull: dict[str, Any], head: str) -> str:
    """Create the review task for this head, or reopen it if it closed unactioned."""
    where = board.tracker(paperclip, target, pull)
    return _review(paperclip, target, heads.Head(pull, head, where))


def _review(paperclip: Call, target: Target, task: heads.Head) -> str:
    """Open the head's review task for an available pool member, or wait for one."""
    choice = routing.choose(task.pull, target.roster)
    if choice.agent:
        action, _ = board.provide(
            paperclip, target, task, choice.agent, busy=target.busy_issues
        )
        return action
    if not choice.waiting:
        raise RuntimeError(
            f"no eligible reviewer: pool {target.reviewer_pool} has no member "
            "besides the author of this pull request"
        )
    board.comment_once(
        paperclip,
        task.where["id"],
        f"No reviewer is available in pool `{target.reviewer_pool}`; the review of "
        f"`{task.head}` waits until a member is. Skipped: " + "; ".join(choice.waiting),
        task.stamp("review-wait"),
    )
    return WAITING


def _author_cooling(  # noqa: PLR0913 -- one wait comment's parts
    paperclip: Call,
    roster: pool.Roster | None,
    task: heads.Head,
    author: str,
    note: str,
    mark: str,
) -> bool:
    """Hold the head while its author is cooling: the fix is that identity's."""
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


def _changes_requested(
    paperclip: Call,
    task: heads.Head,
    verdict: states.Verdict,
    roster: pool.Roster | None = None,
    busy: frozenset[str] | None = frozenset(),
) -> str:
    """Wake the author, pinned to the review that asked for the changes."""
    head = task.head
    author = heads.author_agent(task.pull)
    note = (
        f"Changes requested on `{head}` by review "
        f"`{verdict.review_id}` from `{verdict.login}`. Push any fixes to the branch: the "
        "reviewer then reviews the new head."
    )
    if not author:
        # A human author cannot be woken through Paperclip, so tell the lead once.
        board.comment_once(
            paperclip, task.where["id"], note, task.stamp("changes-human")
        )
        return states.CHANGES_REQUESTED
    if _author_cooling(paperclip, roster, task, author, note, "changes-wait"):
        return WAITING
    updated = board.assign(paperclip, task.where, author, busy=busy)
    if updated.get("assigneeAgentId") != author:
        return DEFERRED
    board.comment_once(paperclip, task.where["id"], note, task.stamp("changes"))
    return states.CHANGES_REQUESTED


def _check_failed(
    paperclip: Call,
    task: heads.Head,
    verdict: states.Verdict,
    roster: pool.Roster | None = None,
    busy: frozenset[str] | None = frozenset(),
) -> str:
    """An approved head cannot land until `campo/check` is green: wake the author."""
    author = heads.author_agent(task.pull)
    note = (
        f"{verdict.reason} Push the fix: a green check on the new head lets "
        "delivery continue."
    )
    if not author:
        # A human author cannot be woken through Paperclip, so tell the lead once.
        board.comment_once(
            paperclip, task.where["id"], note, task.stamp("check-failed-human")
        )
        return states.CHECK_FAILED
    if _author_cooling(paperclip, roster, task, author, note, "check-failed-wait"):
        return WAITING
    updated = board.assign(paperclip, task.where, author, busy=busy)
    if updated.get("assigneeAgentId") != author:
        return DEFERRED
    board.comment_once(paperclip, task.where["id"], note, task.stamp("check-failed"))
    return states.CHECK_FAILED


def _chase(paperclip: Call, target: Target, task: heads.Head, quiet: float) -> str:
    """Chase a head that has been waiting, once per level."""
    number, head = task.number, task.head
    chased = routing.head_task(paperclip, target, task)
    if quiet >= states.ESCALATE:
        lead = _lead(target)
        updated = board.assign(paperclip, task.where, lead, busy=target.busy_issues)
        if lead and updated.get("assigneeAgentId") != lead:
            return DEFERRED
        board.comment_once(
            paperclip,
            chased,
            f"`{number}` has waited {quiet:.0f} SLAs at `{head}` with no "
            "Git host activity. Escalated to the lead.",
            task.stamp("stall"),
        )
        return "escalated"
    board.comment_once(
        paperclip,
        chased,
        f"`{number}` has waited an SLA at `{head}` with no Git host activity. "
        "Still waiting on the next action.",
        task.stamp("nudge"),
    )
    return "nudge"


def _policy(target: Target) -> states.Policy:
    """The delivery policy as the pure classifier wants it."""
    return states.Policy(
        reviewer="",
        fallback="",
        lead=target.lead,
        stall_after=target.sla_hours,
    )


def route_pull(
    paperclip: Call,
    target: Target,
    verdict: states.Verdict,
    now: datetime,
    facts: merge.Facts,
) -> str:
    """Run the rule for this head's verdict and report what was done."""
    pull = facts.pull
    state = verdict.state
    if state == states.DRAFT:
        # A draft gets no new tracker; clear any marker it already has.
        existing = board.find_tracker(
            paperclip, target.company_id, target.project_id, target.slug, pull["number"]
        )
        if existing:
            landing.clear(
                paperclip,
                target.company_id,
                heads.Head(pull, states.head_of(pull), existing),
            )
        return states.DRAFT
    where = board.tracker(paperclip, target, pull)
    task = heads.Head(pull, states.head_of(pull), where)
    action = state
    if state == states.APPROVED:
        landing.update(paperclip, target, task, facts)
    else:
        landing.clear(paperclip, target.company_id, task)
    pending: tuple[str, ...] = ()
    if state in (states.NEEDS_REVIEW, states.STALE_APPROVAL):
        action = _review(paperclip, target, task)
    elif state == states.APPROVED:
        pending = states.pending_requested_agents(
            pull,
            facts.reviews,
            head=task.head,
            inactive_reviewers=facts.inactive_reviewers,
        )
        if pending:
            action = routing.wake_pending(paperclip, target, task, pending)
    elif state == states.CHANGES_REQUESTED:
        action = _changes_requested(
            paperclip, task, verdict, target.roster, target.busy_issues
        )
        review_tasks.remind_reviewers(paperclip, target, task, facts)
    elif state == states.CHECK_FAILED:
        action = _check_failed(
            paperclip, task, verdict, target.roster, target.busy_issues
        )
    _supersede(paperclip, target, task)
    quiet = states.waited(pull, now, target.sla_hours)
    if (state in states.QUIET or pending) and quiet >= 1:
        # Silence past the window is the more urgent news than the state itself:
        # the head stopped being "waiting for a review" and became a stall.
        action = _chase(paperclip, target, task, quiet)
    return action


def _supersede(paperclip: Call, target: Target, task: heads.Head) -> None:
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
    provider: GitProvider, paperclip: Call, target: Target, now: datetime | None = None
) -> dict[str, str]:
    """Map every open pull request to the delivery action taken for its head."""
    moment = now or datetime.now(UTC)
    if target.busy_issues == frozenset():
        target = replace(
            target, busy_issues=board.busy_issues(paperclip, target.company_id)
        )
    inactive = board.inactive_logins(paperclip, target.company_id)
    # Paperclip has no default review stage, so every project issue without one
    # is patched before the pulls are routed. A board that refuses the list must
    # not cost the pulls their run, so the backfill reports and stands down.
    try:
        ranked = target.roster.ranked if target.roster else ()
        board.backfill(paperclip, target, ranked[0] if ranked else "", target.lead)
    except (RuntimeError, OSError, ValueError) as error:
        print(f"delivery backfill skipped: {error}", file=sys.stderr)
    done: dict[str, str] = {}
    for pull in provider.list_open_pulls(target.owner, target.repo):
        head = pull["head"]["sha"]
        key = heads.key(pull["number"], head)
        try:
            rows = provider.list_reviews(target.owner, target.repo, pull["number"])
            checks = provider.list_statuses(target.owner, target.repo, head)
            verdict = states.classify(pull, rows, checks, _policy(target), moment)
            facts = merge.Facts(
                pull, rows, checks, [], target.landing.owner_globs, inactive
            )
            if (
                verdict.state == states.APPROVED
                and states.check(checks, head) == "success"
            ):
                facts = landing.facts_for(provider, target.owner, target.repo, facts)
            done[key] = route_pull(paperclip, target, verdict, moment, facts)
        except (RuntimeError, OSError, ValueError) as error:
            # One bad pull request (HTTP, network/URLError, timeout or JSON) must not
            # delay the others until the next run.
            done[key] = f"{FAILED}: {error}"
    return done


def load_routing(path: str) -> dict[str, Any]:
    """The staged routing settings, which delivery needs for its reviewer pool."""
    if not path:
        raise ValueError("--reviewer-pool needs --routing (routing must be enabled)")
    with open(path, encoding="utf-8") as handle:
        return dict(json.load(handle))


def roster_for(
    paperclip: Call, target: Target, path: str, now: datetime | None = None
) -> pool.Roster:
    """The reviewer pool's members and availability, from the shared module."""
    return pool.build(
        paperclip, target.company_id, load_routing(path), target.reviewer_pool, now
    )


def route_phase(paperclip: Call, target: Target, path: str) -> dict[str, str]:
    """The router phase: it runs before delivery sync and never stops it.

    The routing block is the operator's `routing:` settings, written by apply
    as a JSON file without secrets. An unreadable file or a failing pass is
    reported under `routing` and the delivery phase still runs.
    """
    if not path:
        return {}
    try:
        routing_config = load_routing(path)
        return router.run(
            paperclip,
            router.Place(target.company_id, target.lead),
            routing_config,
            score_path=Path(path).with_name(FILENAME),
            board_owner=paperclip,
        )
    except Exception as error:
        return {"routing": f"{FAILED}: {error}"}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--git-provider", choices=supported_providers(), default="forgejo"
    )
    parser.add_argument("--git-url", help="Git host API origin")
    parser.add_argument(
        "--git-token-file",
        type=Path,
        default=None,
        help="0600 file containing the Git host token",
    )
    parser.add_argument("--repository", required=True, help="owner/repo")
    parser.add_argument("--company-id", required=True)
    parser.add_argument("--project-id", required=True)
    parser.add_argument(
        "--reviewer-pool",
        required=True,
        help="routing pool (role) whose available members review heads",
    )
    parser.add_argument("--lead", default="", help="agent told about stalled heads")
    parser.add_argument("--landing", choices=("merge", "export"), default="export")
    parser.add_argument(
        "--sandbox", default="<name>", help="sandbox name for the export command"
    )
    parser.add_argument(
        "--owner-gated", default="", help="JSON file listing owner-gated paths"
    )
    parser.add_argument(
        "--sla-hours",
        type=float,
        default=SLA_HOURS,
        help="hours a head may wait before it is chased (0 turns chasing off)",
    )
    parser.add_argument(
        "--routing", default="", help="JSON file with the routing settings"
    )
    args = parser.parse_args()
    target = Target(
        args.repository,
        args.company_id,
        args.project_id,
        args.reviewer_pool,
        lead=args.lead,
        sla_hours=args.sla_hours,
        landing=landing.Mode(
            args.landing,
            args.sandbox,
            merge.owner_gated_from(args.owner_gated)
            if args.owner_gated
            else merge.OWNER_GATED,
        ),
    )
    # Tokens come from a file or the environment so they never appear on a command line.
    provider = provider_from_cli(
        args.git_provider, args.git_url, token_file=args.git_token_file
    )
    paperclip = paperclip_from_env()
    hold.exit_if_held(paperclip)
    routed = route_phase(paperclip, target, args.routing)
    try:
        target = replace(target, roster=roster_for(paperclip, target, args.routing))
    except Exception as error:
        # Without the availability facts nobody may be woken: a cooled account
        # would be woken blind. The pass reports it and the next tick retries.
        result = {**routed, "delivery": f"{FAILED}: {error}"}
        json.dump(result, sys.stdout, indent=2)
        sys.stdout.write("\n")
        sys.exit(1)
    result = {**routed, **reconcile(provider, paperclip, target)}
    json.dump(result, sys.stdout, indent=2)
    sys.stdout.write("\n")
    if any(value.startswith(FAILED) for value in result.values()):
        sys.exit(1)


if __name__ == "__main__":
    main()
