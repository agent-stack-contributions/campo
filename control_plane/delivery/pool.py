"""The reviewer pool, resolved through the routing availability module.

`delivery.reviewer_pool` names one routing pool (a role such as `qa`). Delivery asks
the same membership and availability facts the router uses (`router.gather`), so there is
one ledger of cooldowns and no agent-ID roster in YAML. Nothing here is stored: a
`Roster` is built once per reconciler pass and read by the pure rules below.

* a cooled reviewer is never woken: the head goes to the next available member;
* when every eligible member is cooling, the head waits (one comment) and the next pass
  after a reset opens the task;
* a cooled author is not woken on a changes-requested head: the fix belongs to that
  identity, so the head waits for it.
"""

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from control_plane.routing import router, selector, standby

Call = Callable[..., Any]


@dataclass(frozen=True)
class Choice:
    """The agent to wake, or why nobody can be woken right now."""

    agent: str = ""
    waiting: tuple[str, ...] = ()  # one "identity: reason" per cooled eligible member


@dataclass(frozen=True)
class Roster:
    """The reviewer pool's members and the availability of every pooled agent."""

    pool: str
    members: tuple[str, ...] = ()  # eligible members, any availability
    ranked: tuple[str, ...] = ()  # available members, best first
    out: Mapping[str, str] = field(default_factory=dict)  # agent id -> "who: why"
    standby: str = ""  # the pool's standby agent id, when one is available

    replaceable: frozenset[str] = frozenset()

    def choose(self, author: str = "", asked: tuple[str, ...] = ()) -> Choice:
        """Pick the reviewer: a requested one if free, else the best available."""
        for agent in asked:
            if agent and agent != author and agent not in self.out:
                return Choice(agent)
        for agent in self.ranked:
            if agent != author:
                return Choice(agent)
        if self.standby and self.standby != author:
            return Choice(self.standby)
        return Choice(
            waiting=tuple(
                self.out[agent]
                for agent in self.members
                if agent != author and agent in self.out
            )
        )

    def cooling(self, agent: str) -> str:
        """Why this agent cannot take work now, or \"\" when it can (or is unknown)."""
        return self.out.get(agent, "")


def build(
    api: Call,
    company: str,
    routing: Mapping[str, Any],
    pool: str,
    now: datetime | None = None,
) -> Roster:
    """Read Paperclip and rank the reviewer pool. Raises on an unknown pool."""
    if pool not in (routing.get("pools") or {}):
        raise ValueError(f"reviewer_pool {pool} is not a routing pool")
    moment = now or datetime.now(UTC)
    facts = router.gather(api, router.Place(company), routing, moment)
    # `rows` still holds the standby (the handoff needs to find it), so it is
    # dropped here: `free` is primaries only and the standby is chosen below,
    # and only when no primary is free.
    rows = facts.members.get(pool, [])
    held = standby.model(routing, pool)
    primaries = [a for a in rows if not standby.is_standby(a, held)]
    # Availability is the router's ledger. A reviewer's own open-ticket cap is
    # not applied: review is short work, and a full cap would stall every pull
    # request.
    free = sorted(
        (agent for agent in primaries if str(agent["id"]) not in facts.unavailable),
        key=lambda agent: (
            facts.open.get(str(agent["id"]), 0),
            selector.SENIORITY_RANK.get(agent["metadata"][router.SENIORITY], 0),
            router.identity_of(agent),
        ),
    )
    out = {
        str(agent["id"]): f"{router.identity_of(agent)}: "
        f"{facts.unavailable[str(agent['id'])].reason}"
        for agent in facts.by_id.values()
        if (agent.get("metadata") or {}).get(router.ROLE) == pool
        and str(agent["id"]) in facts.unavailable
    }
    # An agent outside the pool (an author) can be cooling too; name it by id.
    for who, state in facts.unavailable.items():
        out.setdefault(
            who,
            f"{router.identity_of(facts.by_id.get(who, {})) or who}: {state.reason}",
        )
    return Roster(
        pool=pool,
        # Exclude unknown/transient unavailability (`until is None`) so delivery
        # never replaces an active reviewer without positive proof they cannot
        # respond. Check both `status` and `lifecycleState` because Paperclip
        # splits runtime status and lifecycle transitions across both fields;
        # checking only one could leave a paused or terminating reviewer holding
        # an active stage indefinitely.
        replaceable=frozenset(
            who
            for who, agent in facts.by_id.items()
            if (who in facts.unavailable and facts.unavailable[who].until is not None)
            or agent.get("status") in ("paused", "terminated")
            or agent.get("lifecycleState") in ("paused", "terminated")
        ),
        members=tuple(str(agent["id"]) for agent in rows),
        ranked=tuple(str(agent["id"]) for agent in free),
        out=out,
        standby=standby.standby_agent(pool, routing, facts) or "",
    )
