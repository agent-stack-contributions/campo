"""Pick the agent that reviews one head, or say why nobody can.

An agent's own pull request is never routed to it: Paperclip refuses a review
stage whose participant is the issue's creator, and a self-review is no review.
A Forgejo-requested agent wins while it is available, then the best available
member of `delivery.reviewer_pool` (see `pool.Roster`). There is no other source
of reviewers: no agent-ID list and no default agent.
"""

from typing import Any

from control_plane.review_wake import pool, states


def choose(pull: dict[str, Any], roster: pool.Roster | None) -> pool.Choice:
    """The reviewer for this head: an agent, a wait, or neither (`Choice()`)."""
    if roster is None:
        return pool.Choice()
    asked = tuple(
        states.agent_of((person or {}).get("login", ""))
        for person in (pull.get("requested_reviewers") or [])
    )
    return roster.choose(states.author_agent(pull), asked)
