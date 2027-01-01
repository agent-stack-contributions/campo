"""The router phase of the delivery reconciler.

One pass reads Paperclip, ranks the pool's members with `selector.select` and
writes at most `assigneeAgentId` plus a marker comment per ticket. It keeps no
state: the availability ledger is rebuilt from heartbeat runs, ownership is read
from the marker comments, and a pass that finds nothing new writes nothing.

What it touches, and what it never does:

* a ticket must carry exactly one `pool:<name>` label. A ticket without one is
  never touched, so a direct assignment stays the Lead's override;
* an unassigned `todo` ticket is routed, most urgent first, once every issue
  that blocks it is `done`. A `todo` ticket is moved again only
  when its latest routing marker names its current assignee, no run of it has
  started, and that member is now unavailable;
* `in_progress`, `in_review` and `blocked` work is never reassigned, and a ticket
  whose assignee differs from the one the router last named is left alone;
* nobody available gives one waiting comment and, after `escalate_after_hours`,
  one assignment to the Lead. Nothing is retried;
* it never writes `assigneeAdapterOverrides` and never touches a profile or model.

A run that failed with a provider limit does not count as "a run started": that
is the failure the router exists to route around. Any other run of the ticket
does, because it holds session context that a new assignee would not have.
"""

import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

from control_plane import identity_score
from control_plane.routing import (
    allowance,
    availability,
    notes,
    pauses,
    ready,
    recovery,
    selector,
    standby,
)
from control_plane.routing import ownership as ownership_guard

Call = Callable[..., Any]

LIMIT = 100
PAGE_BOUND = 100
POOL = "pool:"
TIER = "tier:"
ROLE, IDENTITY, SENIORITY = "campoRole", "campoIdentity", "campoSeniority"
RETIRED = "campoRetired"
OPEN = "todo,in_progress"
LISTED = "backlog,todo,in_progress"
COUNTED = {"todo", "in_progress"}
STARTED_STATUSES = {"queued", "running", "succeeded"}
# `campo:routing:<issue>:<identity>:<seq>`, `campo:routing-wait:<issue>:<seq>`
# and `campo:routing-escalate:<issue>:<seq>` are the only markers this writes.
ROUTED = re.compile(r"<!-- campo:routing:([^:\s]+):([a-z0-9-]+):(\d+) -->")


@dataclass(frozen=True)
class Place:
    company: str
    lead: str = ""


@dataclass
class PassContext:
    scores: identity_score.Snapshot = field(
        default_factory=lambda: identity_score.Snapshot("missing")
    )
    preference: allowance.Preference | None = None
    routed: dict[str, str] = field(default_factory=dict)


@dataclass
class Facts:
    """Everything one pass reads before it decides anything."""

    members: dict[str, list[dict[str, Any]]]
    by_id: dict[str, dict[str, Any]]
    unavailable: dict[str, availability.Unavailable]
    cooling: dict[str, availability.Cooldown]
    runs: list[dict[str, Any]]
    open: dict[str, int]
    context: PassContext = field(default_factory=PassContext)


def names(issue: Mapping[str, Any]) -> list[str]:
    return [
        str(label.get("name") if isinstance(label, dict) else label)
        for label in issue.get("labels") or []
    ]


def listing(
    api: Call, company: str, statuses: str, **extra: str
) -> list[dict[str, Any]]:
    """Every issue of the company in these statuses, paged."""
    rows: list[dict[str, Any]] = []
    for page in range(PAGE_BOUND):
        query = urlencode(
            {"status": statuses, "limit": LIMIT, "offset": page * LIMIT, **extra}
        )
        batch = api(f"/api/companies/{company}/issues?{query}") or []
        rows += batch
        if len(batch) < LIMIT:
            return rows
    raise RuntimeError("issue list exceeded its page bound")


def identity_of(agent: Mapping[str, Any]) -> str:
    return str((agent.get("metadata") or {}).get(IDENTITY) or "")


def pool_members(
    agents: list[dict[str, Any]], pools: Mapping[str, Any]
) -> dict[str, list[dict[str, Any]]]:
    """The live primary agents of each pool that a selector can rank.

    A pool's standby member is held out: it is not a primary candidate, so it
    never enters `selector.select` and can only be reached through
    `standby.standby_agent` when every primary is unavailable.
    """
    out: dict[str, list[dict[str, Any]]] = {name: [] for name in pools}
    for agent in agents:
        meta = agent.get("metadata") or {}
        role = meta.get(ROLE)
        if (
            role in out
            and identity_of(agent)
            and meta.get(SENIORITY) in selector.SENIORITY
            and agent.get("lifecycleState") != "terminated"
            and not meta.get(RETIRED)
        ):
            out[role].append(agent)
    # The standby stays in `members` so `standby.standby_agent` can find it, but
    # `pick` and `delivery.pool.build` both drop it before ranking, so it is
    # never a primary candidate.
    return out


def gather(api: Call, place: Place, routing: Mapping[str, Any], now: datetime) -> Facts:
    """Read the agents, the runs and the open tickets, and build the ledger."""
    company = place.company
    agents = api(f"/api/companies/{company}/agents") or []
    members = pool_members(agents, routing["pools"])
    # Every live pool member counts towards availability, the standby included:
    # a standby that is itself paused or cooling must not be handed work.
    pooled = [agent for rows in members.values() for agent in rows]
    config = routing["cooldown"]
    runs = availability.company_runs(api, company, config, now)
    groups = routing["groups"]
    cooling = availability.cooldowns(
        runs, availability.groups_of(pooled, groups), config, now
    )
    out = availability.availability(
        pooled,
        groups,
        cooling,
        routing.get("local", {}),
        availability.models_probe(),
    )
    counts: dict[str, int] = {}
    for issue in listing(api, company, OPEN):
        who = issue.get("assigneeAgentId")
        if who and issue.get("status") in COUNTED:
            counts[str(who)] = counts.get(str(who), 0) + 1
    return Facts(members, {str(a["id"]): a for a in agents}, out, cooling, runs, counts)


def routing_marks(comments: list[dict[str, Any]]) -> list[tuple[str, int, str]]:
    """The routed markers on an issue, oldest first: (identity, seq, time)."""
    marks = []
    for row in sorted(comments, key=lambda c: str(c.get("createdAt"))):
        found = ROUTED.search(str(row.get("body") or ""))
        if found:
            marks.append((found[2], int(found[3]), str(row.get("createdAt"))))
    return marks


def has(comments: list[dict[str, Any]], marker: str) -> dict[str, Any] | None:
    for row in comments:
        if f"<!-- {marker} -->" in str(row.get("body") or ""):
            return row
    return None


def started(issue: Mapping[str, Any], facts: Facts) -> bool:
    """Whether a run of this ticket has done, or is doing, work."""
    if issue.get("executionRunId") or issue.get("activeRun"):
        return True
    for run in facts.runs:
        if run.get("issueId") != issue["id"]:
            continue
        failed = run.get("status") == "failed"
        if (failed and availability.classify(run) is None) or (
            run.get("status") in STARTED_STATUSES
        ):
            return True
    return False


def comment(api: Call, issue: str, body: str, marker: str) -> None:
    note = f"{body}\n\n<!-- {marker} -->"
    api(f"/api/issues/{issue}/comments", {"body": note})


def pick(  # noqa: PLR0913 -- one ticket's selector inputs
    issue: Mapping[str, Any],
    pool: str,
    routing: Mapping[str, Any],
    facts: Facts,
    marks: list[tuple[str, int, str]],
    now: datetime,
) -> tuple[dict[str, Any], dict[str, str]]:
    """Run the selector for one ticket. Returns (result, identity -> agent id)."""
    held = standby.model(routing, pool)
    rows = [
        agent for agent in facts.members[pool] if not standby.is_standby(agent, held)
    ]
    by_identity = {identity_of(agent): str(agent["id"]) for agent in rows}
    last: dict[str, str] = {}
    for identity, _, stamp in marks:
        last[identity] = stamp
    tiers = [n[len(TIER) :] for n in names(issue) if n.startswith(TIER)]
    tier = max(tiers, key=lambda t: selector.SENIORITY_RANK.get(t, 0), default=None)
    config = routing["pools"][pool]
    result = selector.select(
        {"tier": tier},
        [
            {
                "identity": identity_of(agent),
                "seniority": agent["metadata"][SENIORITY],
                "open": facts.open.get(str(agent["id"]), 0),
                "last_routed": facts.context.routed.get(str(agent["id"]))
                or last.get(identity_of(agent)),
            }
            for agent in rows
        ],
        {
            identity_of(agent): str(agent["id"]) not in facts.unavailable
            for agent in rows
        },
        facts.context.scores,
        {"name": pool, **config},
        preference=facts.context.preference,
        now=now,
    )
    return result, by_identity


def stalled(  # noqa: PLR0913 -- the pass's shared inputs plus the verdict
    api: Call,
    place: Place,
    routing: Mapping[str, Any],
    facts: Facts,
    issue: dict[str, Any],
    result: Mapping[str, Any],
    by_identity: dict[str, str],
    pool: str,
    assignee: str,
    seq: int,
    now: datetime,
) -> str:
    """No primary member is free: hand off to standby, else wait and escalate.

    `result["selected"] is None` covers `no_available_member` and
    `no_eligible_member` alike, so the standby is re-checked against the
    ticket's tier and its own open count before it takes the work.

    An available member who is only at `max_open` will free up, so the ticket
    stays queued: no comment and no escalation, which would cost the Lead a turn.
    A limit of 0 never frees up, so it doesn't count as busy.
    """
    stand = standby.standby_agent(pool, routing, facts)
    cap = routing["pools"][pool]["max_open"]
    if stand is not None and standby.can_take(stand, result.get("tier"), facts, cap):
        return standby.handoff(
            api, issue, result, facts, stand, assignee, seq, now, comment
        )
    if any(
        item["status"] == "over_max_open"
        and item["available"]
        and cap[item["seniority"]] > 0
        for item in result["candidates"]
    ):
        return "queued"
    return wait(api, place, routing, facts, issue, result, by_identity, seq, now)


def _pool_if_eligible(issue: dict[str, Any], facts: Facts) -> str:
    pools = [n[len(POOL) :] for n in names(issue) if n.startswith(POOL)]
    if len(pools) != 1:
        return ":ambiguous-pool"
    pool = pools[0]
    if pool not in facts.members:
        return ":unknown-pool"
    if issue.get("status") != "todo" or issue.get("assigneeUserId"):
        return ":left-alone"
    return pool


def route_issue(  # noqa: C901, PLR0913 -- ownership plus the pass's shared inputs
    api: Call,
    place: Place,
    routing: Mapping[str, Any],
    facts: Facts,
    issue: dict[str, Any],
    now: datetime,
) -> str:
    """The action taken for one pooled ticket."""
    pool = _pool_if_eligible(issue, facts)
    if pool.startswith(":"):
        return pool[1:]
    ownership_result = ownership_guard.action(api, routing, issue, pool)
    if ownership_result:
        return ownership_result
    assignee = str(issue.get("assigneeAgentId") or "")
    comments = api(f"/api/issues/{issue['id']}/comments") or []
    marks = routing_marks(comments)
    if assignee:
        owner = facts.by_id.get(assignee)
        if not marks or owner is None or marks[-1][0] != identity_of(owner):
            return "left-alone"
        if assignee not in facts.unavailable or started(issue, facts):
            return "left-alone"
    waiting_on = ready.blockers(issue)
    if waiting_on:
        return f"blocked by {', '.join(waiting_on)}"
    result, by_identity = pick(issue, pool, routing, facts, marks, now)
    seq = len(marks) + 1
    ident = issue.get("identifier") or issue["id"]
    if result["selected"] is None:
        return stalled(
            api,
            place,
            routing,
            facts,
            issue,
            result,
            by_identity,
            pool,
            assignee,
            seq,
            now,
        )
    chosen = by_identity[result["selected"]]
    fresh = api(f"/api/issues/{issue['id']}") or {}
    # Re-check after selection: another team may have claimed the initiative
    # while this pass was ranking candidates.
    fresh_ownership = ownership_guard.action(api, routing, fresh, pool, refresh=False)
    if fresh_ownership:
        return fresh_ownership
    if (
        fresh.get("status") != "todo"
        or str(fresh.get("assigneeAgentId") or "") != assignee
        or ready.blockers(fresh)
    ):
        return "left-alone"
    api(f"/api/issues/{issue['id']}", {"assigneeAgentId": chosen}, "PATCH")
    facts.open[chosen] = facts.open.get(chosen, 0) + 1
    if assignee:
        facts.open[assignee] = max(facts.open.get(assignee, 1) - 1, 0)
    facts.context.routed[chosen] = now.isoformat()
    comment(
        api,
        issue["id"],
        notes.explanation(result, facts, by_identity, assignee),
        f"campo:routing:{ident}:{result['selected']}:{seq}",
    )
    return f"routed to {result['selected']}"


def wait(  # noqa: PLR0913 -- the same inputs as route_issue plus the verdict
    api: Call,
    place: Place,
    routing: Mapping[str, Any],
    facts: Facts,
    issue: dict[str, Any],
    result: Mapping[str, Any],
    by_identity: Mapping[str, str],
    seq: int,
    now: datetime,
) -> str:
    """Nobody can take the ticket: say so once, and escalate once after a delay."""
    ident = issue.get("identifier") or issue["id"]
    comments = api(f"/api/issues/{issue['id']}/comments") or []
    marker = f"campo:routing-wait:{ident}:{seq}"
    waiting = has(comments, marker)
    if waiting is None:
        earliest = min((c.until for c in facts.cooling.values()), default=None)
        until = f"; earliest {earliest:%H:%MZ}" if earliest else ""
        lines = notes.skipped(result, facts, by_identity)
        comment(
            api,
            issue["id"],
            f"Pool {result['pool']}: no available member ({result['reason']})"
            f"{until}. Waiting; this is not retried."
            + ("\nSkipped: " + "; ".join(lines) + "." if lines else ""),
            marker,
        )
        return "waiting"
    since = availability.moment(waiting.get("createdAt"))
    due = timedelta(hours=routing["escalate_after_hours"])
    mark = f"campo:routing-escalate:{ident}:{seq}"
    if since is None or now - since < due or not place.lead:
        return "waiting"
    if has(comments, mark) is not None:
        return "escalated"
    api(f"/api/issues/{issue['id']}", {"assigneeAgentId": place.lead}, "PATCH")
    comment(
        api,
        issue["id"],
        f"Pool {result['pool']}: nobody took this in "
        f"{routing['escalate_after_hours']} h. Assigned to the Lead.",
        mark,
    )
    return "escalated"


def run(  # noqa: PLR0913 -- routing, score, and credential inputs
    api: Call,
    place: Place,
    routing: Mapping[str, Any],
    now: datetime | None = None,
    *,
    score_path: Path | None = None,
    routing_path: Path | None = None,
    reviewer_pool: str = "",
    board_owner: Call | None = None,
) -> dict[str, str]:
    """One routing pass. Maps `routing:<issue>` to the action taken.

    A failure on one ticket is reported under its key and does not stop the
    others, whatever the error. If the PATCH lands and its marker comment
    then fails, the ticket stays assigned without a marker and is never
    re-routed; the failure shows here. A disabled or absent routing block does nothing at all.
    """
    if not routing or not routing.get("enabled"):
        return {}
    moment = now or datetime.now(UTC)
    done: dict[str, str] = {}
    agents = api(f"/api/companies/{place.company}/agents") or []
    # Reconcile quota and local-model health pauses first so the ledger `gather`
    # reads below already reflects the pauses and resumes this tick, and the
    # pool/standby selection routes around a member whose endpoint just went
    # down or came back.
    runs = availability.company_runs(api, place.company, routing["cooldown"], moment)
    groups = availability.groups_of(agents, routing["groups"])
    reconciled = pauses.reconcile_pauses(
        api,
        agents,
        moment,
        routing.get("local", {}),
        availability.models_probe(),
        runs=runs,
        agent_groups=groups,
    )
    for who, action in reconciled.items():
        done[f"availability:{who}"] = action
    agents = api(f"/api/companies/{place.company}/agents") or []
    owner = recovery.owner_caller(board_owner)
    for key, action in recovery.reconcile_limits(
        api,
        runs,
        agents,
        moment,
        reconciler=owner,
        enabled=routing.get("recovery", True),
    ).items():
        done[key] = action
    facts = gather(api, place, routing, moment)
    allowance.attach(facts, groups, routing_path, routing, moment, reviewer_pool)
    if score_path is not None:
        facts.context.scores = identity_score.read(score_path, moment)
    # Paperclip's list endpoint omits `blockedBy` unless `includeBlockedBy=true`
    # is passed (verified live: 0/50 without vs 50/50 with), whereas the single-issue
    # GET `/api/issues/{id}` re-read inside `route_issue` includes `blockedBy` by
    # default. Dropping `includeBlockedBy=true` here silently disables blocker checks
    # and routes blocked pooled tickets to agents. Before changing either call,
    # re-verify both endpoints against a real Paperclip server.
    pooled = [
        issue
        for issue in listing(api, place.company, LISTED, includeBlockedBy="true")
        if any(n.startswith(POOL) for n in names(issue))
        and issue.get("status") == "todo"
    ]
    for issue in sorted(pooled, key=ready.urgency):
        key = f"routing:{issue.get('identifier') or issue['id']}"
        try:
            done[key] = route_issue(api, place, routing, facts, issue, moment)
        except Exception as error:
            done[key] = f"failed: {error}"
    return {k: v for k, v in done.items() if v != "left-alone"}
