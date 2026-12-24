"""Decide which task a pull request belongs to and which agent wrote it."""

import re
from dataclasses import dataclass
from typing import Any

from control_plane.advisory import paperclip_evidence

Row = dict[str, Any]
# A comment that opens or references the task's pull request, e.g. "PR #117".
_PR_LINK = re.compile(r"(?:pull request|PR)\s+#(\d+)", re.IGNORECASE)


def _mentioned(comment: Row, repo: str) -> int | None:
    """The pull request a comment names, by number or by address."""
    body = comment.get("body") or ""
    match = _PR_LINK.search(body)
    return int(match[1]) if match else paperclip_evidence.mentioned_pull(body, repo)


@dataclass(frozen=True)
class Link:
    """One place where a task registers or names a pull request."""

    guess: bool  # False when Paperclip registered the pull request on the task
    at: str
    issue: str
    number: int
    agent: str | None


def links(issue: str, children: Row, products: list[Row], repo: str) -> list[Link]:
    """Every pull request the task registered or names, with the agent behind it."""
    agents = {run.get("id"): run.get("agentId") for run in children["runs"]}
    found = []
    for product in products:
        number = paperclip_evidence.pull_number(product, repo)
        if number is not None:
            agent = agents.get(product.get("createdByRunId"))
            at = str(product.get("createdAt") or "")
            found.append(Link(False, at, issue, number, agent))
    for comment in children["comments"]:
        number = _mentioned(comment, repo)
        if number is not None:
            at = str(comment.get("createdAt") or "")
            found.append(Link(True, at, issue, number, comment.get("authorAgentId")))
    return found


def owners(found: list[Link]) -> dict[str, tuple[int, str | None]]:
    """Give each pull request to one task: `{issue: (number, author agent)}`.

    A lead's or reviewer's task often names the same pull request. Counting it there
    too would add a delivery and credit the wrong agent. The task that registered it
    wins, then the task that named it first. A task has one delivery: a registered pull
    request before a named one, then the first in Paperclip's newest-first list.
    """
    chosen: dict[str, Link] = {}
    for link in found:
        current = chosen.get(link.issue)
        if current is None or (current.guess and not link.guess):
            chosen[link.issue] = link
    owned: dict[str, tuple[int, str | None]] = {}
    for number in sorted({link.number for link in chosen.values()}):
        claims = sorted(
            (link for link in found if link.number == number),
            key=lambda link: (link.guess, link.at),
        )
        owner = next(c for c in claims if chosen[c.issue].number == number)
        # Only the owning task can name the author. Another task's comment may come from
        # a lead or reviewer, so without evidence here the pull request has no author.
        agents = (c.agent for c in claims if c.issue == owner.issue and c.agent)
        owned[owner.issue] = (number, next(agents, None))
    return owned
