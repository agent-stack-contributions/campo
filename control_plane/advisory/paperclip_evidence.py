"""Read scorecard facts from what Paperclip records itself.

A Campo sandbox labels its agents and gives each one its own Forgejo account. Paperclip
Cloud, and any server where people create agents by hand, has neither. These functions
fall back to Paperclip's own records: the agent's name, role and model, the run that
registered a pull request, and the review decisions on a task. They do no I/O.
"""

import re
from typing import Any
from uuid import UUID

Row = dict[str, Any]
# Paperclip's `usageJson.billingType`, mapped to the scorecard's billing modes. A
# subscription run still reports an estimated `costUsd`; without this mapping the
# scorecard would count that estimate as money spent. Overage is charged on top of the
# subscription, so it counts as spending. Other types keep the existing rules.
BILLING = {
    "metered_api": "api",
    "subscription_included": "subscription",
    "subscription_overage": "api",
}
VERDICTS = {"approved": "APPROVED", "changes_requested": "REQUEST_CHANGES"}


def _object(value: Any) -> Row:
    return value if isinstance(value, dict) else {}


def clean_label(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    return value.strip() or None


def _known(value: Any) -> str | None:
    return value if isinstance(value, str) and value not in ("", "unknown") else None


def labels(agent: Row) -> Row:
    """Campo's labels for an agent, or Paperclip's own name, role and model."""
    metadata = _object(agent.get("metadata"))
    return {
        "campoIdentity": metadata.get("campoIdentity") or _known(agent.get("name")),
        "campoRole": clean_label(metadata.get("campoRole"))
        or _known(clean_label(agent.get("role"))),
        "campoModel": metadata.get("campoModel")
        or _known(_object(agent.get("adapterConfig")).get("model")),
        "campoSeniority": metadata.get("campoSeniority"),
    }


def billing_mode(run: Row) -> str | None:
    """The run's explicit billing mode, or the one Paperclip's billing type means."""
    billing_type = _object(run.get("usageJson")).get("billingType")
    mode = run.get("billingMode") or BILLING.get(str(billing_type))
    return str(mode) if mode else None


def used_model(runs: list[Row], agent_id: str, configured: str | None) -> str | None:
    """The model that did the work, which can differ from today's setting.

    Several models on one task can't be told apart in one delivery, so that is None.
    """
    models = {
        _known(_object(run.get("usageJson")).get("model"))
        for run in runs
        if run.get("agentId") == agent_id
    } - {None}
    if not models:
        return configured
    return models.pop() if len(models) == 1 else None


def pull_number(product: Row, repo: str) -> int | None:
    """The number of a pull request that a task links in this repository."""
    if product.get("type") != "pull_request":
        return None
    match = _pull_url(repo).search(str(product.get("url") or ""))
    return int(match.group(1)) if match else None


def _pull_url(repo: str) -> re.Pattern[str]:
    return re.compile(rf"/{re.escape(repo)}/pulls?/(\d+)(?!\d)", re.IGNORECASE)


def mentioned_pull(body: str, repo: str) -> int | None:
    """The first pull request in this repository whose address a comment gives."""
    match = _pull_url(repo).search(body) if repo else None
    return int(match.group(1)) if match else None


def account(agent_id: Any) -> str | None:
    """The account name Campo gives an agent, so both setups share one author check.

    `ACCOUNT` in `control_plane/delivery/states.py` defines and parses this format:
    "pc-" and the agent's UUID without hyphens. Change both together, or `agent_of`
    no longer finds the author and `independent` can't spot an agent's own approval.
    """
    try:
        return "pc-" + UUID(str(agent_id)).hex
    except ValueError:
        return None


def decisions(activity: list[Row]) -> list[Row]:
    """Review decisions on a task, in the shape of Git host reviews.

    Paperclip logs the decision ID with the update that made it and repeats it in later
    updates, so only the oldest entry for each ID counts.
    """
    seen: set[str] = set()
    reviews = []
    for entry in sorted(activity, key=lambda row: str(row.get("createdAt") or "")):
        state = _object(_object(entry.get("details")).get("executionState"))
        decision, verdict = (
            state.get("lastDecisionId"),
            VERDICTS.get(str(state.get("lastDecisionOutcome"))),
        )
        if not isinstance(decision, str) or decision in seen:
            continue
        seen.add(decision)
        if verdict:
            # A person's decision has no agent ID. `states.independent` ignores a review
            # without a login, so give people one that can't match an agent's account.
            login = account(entry.get("agentId")) or "paperclip-user"
            reviews.append(
                {
                    "state": verdict,
                    "submitted_at": entry.get("createdAt"),
                    "user": {"login": login},
                }
            )
    return reviews


_MONITOR_POLL_ACTIONS = ("issue.monitor_poll_recorded", "issue.external_job_completed")


def monitor_polls(activity: list[Row]) -> list[Row]:
    """Extract external-job and fallback poll outcomes from Paperclip activity rows.

    Deduplicates repeated entries when Paperclip returns a string ``id`` and preserves
    only rows carrying a string ``createdAt`` timestamp and a boolean
    ``details.changed`` flag.
    """
    seen: set[str] = set()
    polls: list[Row] = []
    for entry in sorted(activity, key=lambda row: str(row.get("createdAt") or "")):
        action = entry.get("action")
        if action not in _MONITOR_POLL_ACTIONS:
            continue
        entry_id = entry.get("id")
        if isinstance(entry_id, str) and entry_id:
            if entry_id in seen:
                continue
            seen.add(entry_id)
        created_at = entry.get("createdAt")
        changed = _object(entry.get("details")).get("changed")
        if (
            not isinstance(created_at, str)
            or not created_at
            or not isinstance(changed, bool)
        ):
            continue
        polls.append({"at": created_at, "changed": changed, "action": action})
    return polls
