"""Pick the agent that reviews one head, or refuse rather than loop.

An agent's own pull request is never routed to it: Paperclip refuses a review
stage whose participant is the issue's creator, and a self-review is no review.
The requested Forgejo reviewer wins when Forgejo names an agent, then the
configured pool, then the default, and `""` means nobody is left who may review.
"""

from typing import Any

from campo_app.review_wake import states


def reviewer(
    pull: dict[str, Any], pool: tuple[str, ...] = (), default: str = ""
) -> str:
    """The agent that should review this head, or "" when none is eligible."""
    author = states.author_agent(pull)
    asked = [
        states.agent_of((person or {}).get("login", ""))
        for person in (pull.get("requested_reviewers") or [])
    ]
    candidates = tuple(asked) + tuple(pool) + ((default,) if default else ())
    for candidate in candidates:
        if candidate and candidate != author:
            return candidate
    return ""
