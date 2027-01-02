"""Route a stalled pool to its standby member.

When every primary member of a role pool is unavailable (paused, in error, or
cooling on a quota window), work routes to the pool's optional standby member
instead of stalling. The standby is a distinct agent identity with its own model
binding, named by the pool's `standby` model in the routing config, so a handoff
never silently swaps a primary member's model. This module is pure routing: it
holds no state and reads availability from the same ledger the router builds.

The standby is held out of primary selection: `router.pool_members` and
`delivery.pool.build` both drop the standby model from the members a selector
can rank, so the standby becomes a candidate only through `standby_agent`, and
only when no primary member is free.
"""

from collections.abc import Callable, Mapping
from typing import Any

from control_plane.routing import availability, intents, ready

Call = Callable[..., Any]

SENIORITY = "campoSeniority"


def model(routing: Mapping[str, Any], pool: str) -> str:
    """The pool's configured standby model, or "" when it declares none."""
    return str((routing.get("pools", {}).get(pool) or {}).get("standby") or "")


def is_standby(agent: Mapping[str, Any], standby_model: str) -> bool:
    """Whether this agent is the pool's standby member.

    An empty `standby_model` means the pool declares no standby, so nothing is
    held out and every member stays a primary candidate.
    """
    if not standby_model:
        return False
    return (agent.get("metadata") or {}).get(availability.MODEL) == standby_model


def standby_agent(pool: str, routing: Mapping[str, Any], facts: Any) -> str | None:
    """The pool's standby agent id when it exists and can take work now.

    Returned only when the standby member is present in the pool and is not in
    the router's unavailable ledger, so work routes to a real, free person. The
    caller still applies the ticket's tier and the standby's own load.
    """
    wanted = model(routing, pool)
    if not wanted:
        return None
    for agent in facts.members.get(pool, []):
        if is_standby(agent, wanted) and str(agent["id"]) not in facts.unavailable:
            return str(agent["id"])
    return None


def can_take(
    stand: str, tier: str | None, facts: Any, max_open: Mapping[str, int]
) -> bool:
    """Whether the standby member clears the ticket's tier and its own load.

    A standby answers the same bar as a primary: it must be senior enough for
    the ticket and under the pool's open-ticket cap for its own seniority, so a
    `senior` ticket never lands on a `junior` standby and an overloaded standby
    is skipped. `max_open` maps a seniority to a limit, exactly as the selector
    reads it.
    """
    from control_plane.routing import selector  # local import: avoids a cycle

    agent = facts.by_id.get(stand)
    if agent is None:
        return False
    seniority = (agent.get("metadata") or {}).get(SENIORITY)
    if seniority not in selector.SENIORITY:
        return False
    if tier is not None and selector.SENIORITY_RANK[seniority] < (
        selector.SENIORITY_RANK.get(tier, 0)
    ):
        return False
    cap = max_open.get(seniority)
    return cap is None or facts.open.get(stand, 0) < cap


def handoff(  # noqa: PLR0913 -- the pass's shared inputs plus the standby
    api: Call,
    issue: dict[str, Any],
    result: Mapping[str, Any],
    facts: Any,
    stand: str,
    assignee: str,
    seq: int,
    now: Any,
    comment: Call,
    *,
    write_intent: Call | None = None,
    patch_assignment: Call | None = None,
) -> str:
    """Route a stalled pooled ticket to the standby member, once.

    The handoff writes the durable intent comment before the assignee PATCH and
    writes the standard `campo:routing:<issue>:<identity>:<seq>` marker after
    the PATCH. The marker uses `campoIdentity` (legacy agent-ID markers remain
    readable), so the next pass sees a router-owned ticket and can move it again
    if the standby itself becomes unavailable. It updates the pass's open counts
    and routed timestamps exactly as a primary assignment does, so several
    stalled tickets in one pass respect the standby's load.
    """
    ident = issue.get("identifier") or issue["id"]
    fresh = api(f"/api/issues/{issue['id']}") or {}
    if (
        fresh.get("status") != "todo"
        or str(fresh.get("assigneeAgentId") or "") != assignee
        or ready.blockers(fresh)
    ):
        return "left-alone"
    owner = facts.by_id.get(stand, {})
    identity = str((owner.get("metadata") or {}).get("campoIdentity") or stand)
    write_intent = write_intent or intents.write_intent
    patch_assignment = patch_assignment or intents.patch_assignment
    write_intent(api, issue, result["pool"], ident, seq, stand, identity, assignee)
    patch_assignment(api, issue, result["pool"], ident, stand, identity, seq)
    facts.open[stand] = facts.open.get(stand, 0) + 1
    if assignee:
        facts.open[assignee] = max(facts.open.get(assignee, 1) - 1, 0)
    facts.context.routed[stand] = now.isoformat()
    comment(
        api,
        issue["id"],
        f"Pool {result['pool']}: no primary member is available "
        f"({result['reason']}). Routed to the standby member.",
        f"campo:routing:{ident}:{identity}:{seq}",
    )
    return f"routed to standby {stand}"
