"""The reviewer pool, resolved through the routing availability module (M3.2-R5).

`delivery.reviewer_pool` names one routing pool (a role such as `qa`). Review-wake asks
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

from control_plane.routing import router, selector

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

    def choose(self, author: str = "", asked: tuple[str, ...] = ()) -> Choice:
        """Pick the reviewer: a requested one if free, else the best available."""
        for agent in asked:
            if agent and agent != author and agent not in self.out:
                return Choice(agent)
        for agent in self.ranked:
            if agent != author:
                return Choice(agent)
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
    rows = facts.members.get(pool, [])
    # Availability is the router's ledger. A reviewer's own open-ticket cap is not
    # applied: review is short work, and a full cap would stall every pull request.
    free = sorted(
        (agent for agent in rows if str(agent["id"]) not in facts.unavailable),
        key=lambda agent: (
            facts.open.get(str(agent["id"]), 0),
            selector.SENIORITY_RANK.get(agent["metadata"][router.SENIORITY], 0),
            router.identity_of(agent),
        ),
    )
    out = {
        str(agent["id"]): f"{router.identity_of(agent)}: "
        f"{facts.unavailable[str(agent['id'])].reason}"
        for agent in rows
        if str(agent["id"]) in facts.unavailable
    }
    # An agent outside the pool (an author) can be cooling too; name it by id.
    for who, state in facts.unavailable.items():
        out.setdefault(
            who,
            f"{router.identity_of(facts.by_id.get(who, {})) or who}: {state.reason}",
        )
    return Roster(
        pool=pool,
        members=tuple(str(agent["id"]) for agent in rows),
        ranked=tuple(str(agent["id"]) for agent in free),
        out=out,
    )
