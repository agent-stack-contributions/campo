"""The router phase of the delivery reconciler (M3.2-R4).

One pass reads Paperclip, ranks the pool's members with `selector.select` and
writes at most `assigneeAgentId` plus a marker comment per ticket. It keeps no
state: the availability ledger is rebuilt from heartbeat runs, ownership is read
from the marker comments, and a pass that finds nothing new writes nothing.

What it touches, and what it never does:

* a ticket must carry exactly one `pool:<name>` label. A ticket without one is
  never touched, so a direct assignment stays the Lead's override;
* an unassigned `todo` ticket is routed. A `todo` ticket is moved again only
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
from control_plane.routing import availability, pauses, selector, standby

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


def listing(api: Call, company: str, statuses: str) -> list[dict[str, Any]]:
    """Every issue of the company in these statuses, paged."""
    rows: list[dict[str, Any]] = []
    for page in range(PAGE_BOUND):
        query = urlencode({"status": statuses, "limit": LIMIT, "offset": page * LIMIT})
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
    # `pick` and `review_wake.pool.build` both drop it before ranking, so it is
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

    def fetch(offset: int, limit: int) -> list[dict[str, Any]]:
        query = urlencode({"limit": limit, "offset": offset})
        return api(f"/api/companies/{company}/heartbeat-runs?{query}") or []

    # `availability.lookback` caps pagination at MAX_PAGES * PAGE_SIZE (5,000)
    # runs. If a company exceeds that inside `cooldown.max_hours`, the ledger
    # may miss a recent 429/quota failure, so hold routing rather than risk
    # assigning work to a cooling quota group.
    runs, truncated = availability.lookback(fetch, now, config["max_hours"])
    if truncated:
        raise RuntimeError(
            "heartbeat-run lookback truncated at "
            f"{availability.MAX_PAGES * availability.PAGE_SIZE} runs; "
            "holding routing rather than routing on an incomplete cooldown ledger"
        )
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


def skipped(
    result: Mapping[str, Any], facts: Facts, by_identity: Mapping[str, str]
) -> list[str]:
    lines = []
    for item in result["candidates"]:
        if item["status"] == "candidate":
            continue
        why = item["status"]
        state = facts.unavailable.get(by_identity[item["identity"]])
        if item["status"] == "unavailable" and state is not None:
            why = state.reason
        lines.append(f"{item['identity']}: {why}")
    return lines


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
    """
    stand = standby.standby_agent(pool, routing, facts)
    cap = routing["pools"][pool]["max_open"]
    if stand is not None and standby.can_take(stand, result.get("tier"), facts, cap):
        return standby.handoff(
            api, issue, result, facts, stand, assignee, seq, now, comment
        )
    return wait(api, place, routing, facts, issue, result, by_identity, seq, now)


def route_issue(  # noqa: PLR0913 -- the pass's shared inputs
    api: Call,
    place: Place,
    routing: Mapping[str, Any],
    facts: Facts,
    issue: dict[str, Any],
    now: datetime,
) -> str:
    """The action taken for one pooled ticket."""
    pools = [n[len(POOL) :] for n in names(issue) if n.startswith(POOL)]
    if len(pools) != 1:
        return "ambiguous-pool"
    pool = pools[0]
    if pool not in facts.members:
        return "unknown-pool"
    if issue.get("status") != "todo" or issue.get("assigneeUserId"):
        return "left-alone"
    assignee = str(issue.get("assigneeAgentId") or "")
    comments = api(f"/api/issues/{issue['id']}/comments") or []
    marks = routing_marks(comments)
    if assignee:
        owner = facts.by_id.get(assignee)
        if not marks or owner is None or marks[-1][0] != identity_of(owner):
            return "left-alone"
        if assignee not in facts.unavailable or started(issue, facts):
            return "left-alone"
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
    if (
        fresh.get("status") != "todo"
        or str(fresh.get("assigneeAgentId") or "") != assignee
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
        explanation(result, facts, by_identity, assignee),
        f"campo:routing:{ident}:{result['selected']}:{seq}",
    )
    return f"routed to {result['selected']}"


def explanation(
    result: Mapping[str, Any],
    facts: Facts,
    by_identity: Mapping[str, str],
    previous: str,
) -> str:
    lines = [
        f"Routed to {result['selected']} from pool {result['pool']} "
        f"(tier {result['tier']}, reason: {result['reason']}).",
        f"Ranking: {', '.join(result['ranking'])}.",
    ]
    snapshot = result["snapshot"]
    reasons = result["track_record"]["skip_reasons"]
    if snapshot["status"] != "ok":
        lines.append(f"Track record: {facts.context.scores.reason}.")
    else:
        records = "; ".join(
            f"{item['identity']}: n={item['n']}, score={item['score']}"
            for item in result["candidates"]
            if item["status"] == "candidate"
        )
        suffix = f"; {', '.join(reasons)}" if reasons else ""
        lines.append(
            f"Track record ({snapshot['age_seconds']}s old{suffix}): {records}."
        )
    if previous:
        lines.append("Moved from a member that became unavailable.")
    rest = skipped(result, facts, by_identity)
    if rest:
        lines.append("Skipped: " + "; ".join(rest) + ".")
    if facts.cooling:
        lines.append(
            "Cooling: "
            + "; ".join(f"{g} until {c.until:%H:%MZ}" for g, c in facts.cooling.items())
            + "."
        )
    return "\n".join(lines)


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
        lines = skipped(result, facts, by_identity)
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


def run(
    api: Call,
    place: Place,
    routing: Mapping[str, Any],
    now: datetime | None = None,
    *,
    score_path: Path | None = None,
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
    reconciled = pauses.reconcile_pauses(
        api,
        agents,
        moment,
        routing.get("local", {}),
        availability.models_probe(),
    )
    for who, action in reconciled.items():
        done[f"availability:{who}"] = action
    # `gather` reads the agents again so it sees the pauses this pass just
    # wrote; the extra read is the cost of routing on the fresh ledger.
    facts = gather(api, place, routing, moment)
    if score_path is not None:
        facts.context.scores = identity_score.read(score_path, moment)
    pooled = [
        issue
        for issue in listing(api, place.company, LISTED)
        if any(n.startswith(POOL) for n in names(issue))
        and issue.get("status") == "todo"
    ]
    for issue in sorted(pooled, key=lambda i: str(i.get("createdAt"))):
        key = f"routing:{issue.get('identifier') or issue['id']}"
        try:
            done[key] = route_issue(api, place, routing, facts, issue, moment)
        except Exception as error:
            done[key] = f"failed: {error}"
    return {k: v for k, v in done.items() if v != "left-alone"}
