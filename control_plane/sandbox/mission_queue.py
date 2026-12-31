"""Rendering helpers for standing team mission queues.

Owns the queue body (``describe``) and the creation payload
(``queue_payload``) plus the small marker and window helpers they share,
so ``missions`` stays within the module line cap.
"""

import re
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from control_plane.common.constants import SLUG_MAX_LENGTH

MARKER_PREFIX = "<!-- campo:mission:"
MARKER_SUFFIX = " -->"
# The marker must only match slugs parse() can declare: hyphens only, at
# most SLUG_MAX_LENGTH (63) characters. A looser pattern would let a
# hand-copied marker be parked that no config could ever declare.
MARKER_RE = re.compile(
    rf"<!-- campo:mission:([a-z0-9][a-z0-9-]{{0,{SLUG_MAX_LENGTH - 1}}}) -->"
)
REPORTING_MODES = ("per_child", "batched", "decisions_only")
PRIORITIES = ("low", "medium", "high", "critical")
# The only sources a mission may name. Naming one permits discovery from it;
# it does not require the lead to use it, and no other source may be used.
SOURCES = (
    "issue_tracker",
    "product_observation",
    "operational_evidence",
    "user_feedback",
    "other_teams",
)

SOURCE_LABELS = {
    "issue_tracker": "an issue tracker",
    "product_observation": "direct product observations",
    "operational_evidence": "operational evidence",
    "user_feedback": "user feedback",
    "other_teams": "other teams",
}


def marker_for(slug: str) -> str:
    return f"{MARKER_PREFIX}{slug}{MARKER_SUFFIX}"


def slug_from(issue: Mapping[str, Any]) -> str | None:
    desc = issue.get("description")
    if not isinstance(desc, str):
        return None
    # Only the first line counts: describe() writes the marker there, so a
    # child issue that quotes the queue body (as the queue instructs the
    # lead to open) is not mistaken for the queue itself.
    lines = desc.splitlines()
    if not lines:
        return None
    found = MARKER_RE.fullmatch(lines[0])
    return found.group(1) if found else None


def _parse_dt(text: str) -> datetime:
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


def _zulu(text: str) -> str:
    """Normalize an ISO 8601 UTC timestamp to the ``Z`` form Paperclip accepts."""
    return _parse_dt(text).astimezone(UTC).isoformat().replace("+00:00", "Z")


def _in_window(spec: Mapping[str, Any], now: datetime) -> bool:
    return _parse_dt(spec["starts_at"]) <= now < _parse_dt(spec["ends_at"])


def _active(spec: Mapping[str, Any], now: datetime) -> bool:
    return bool(spec.get("enabled", True)) and _in_window(spec, now)


def _reporting_rule(reporting: str) -> str:
    timing = "once per batch" if reporting == "batched" else "when recording a decision"
    comparison = (
        "If tasks asked the same question or used the same data, compare their "
        f"results {timing} with each other and with earlier children. "
        "Explain what changed "
        "in the decision, what independent evidence each added, its cost if known "
        "and what remains unresolved for the customer."
    )
    choice = (
        "continue, combine, switch approach, involve another specialty or stop. "
        "Linking a reused issue and declining an immaterial finding also count "
        "as decisions. Say why."
    )
    if reporting == "batched":
        return (
            "- Do not update the queue for each finished child. When you next work "
            "on this queue for another reason, post one summary of outcomes for "
            "finished children and linked issues that no earlier summary on this "
            "queue links to. Link each one. Skip empty batches. "
            f"{comparison} Record the decision: {choice}"
        )
    if reporting == "decisions_only":
        return (
            "- A finished child with no question needs no acknowledgement. "
            f"Write on this queue only when you make or change a decision: {choice} "
            f"{comparison} "
            # Paperclip wake delivery is unchanged here (docs/configuration.md);
            # this mode adjusts instructions only. Check Paperclip's turn-comment
            # requirement before removing this fallback line.
            "If Paperclip requires a comment on an assignment or review turn "
            "with no decision, leave one short line."
        )
    # Keep existing queues byte-identical on upgrade.
    return (
        "- When a child finishes, record its outcome and the decision on "
        "this queue so the next prioritization can build on it. If earlier "
        "children asked the same question or used the same data, also record "
        "what this one changed in the decision, what new independent evidence "
        "it added, its cost if known, and what remains unresolved for the "
        "customer. Then choose: continue, combine, switch approach, involve "
        "another specialty or stop, and say why."
    )


def describe(slug: str, spec: Mapping[str, Any]) -> str:
    """The standing-queue body: outcome, window, sources and decision rules."""
    sources = ", ".join(SOURCE_LABELS[source] for source in spec["sources"])
    # Fall back to "per_child" for unrecognized values (e.g. from a newer CLI)
    # so describe() and _reporting_rule() never render contradictory rules.
    raw_reporting = spec.get("reporting", "per_child")
    reporting = raw_reporting if raw_reporting in REPORTING_MODES else "per_child"
    lines = [
        marker_for(slug),
        "",
        f"Standing mission: {spec['title']}",
        "",
        f"Business outcome: {spec['outcome']}",
        "",
        f"Active window: {spec['starts_at']} to {spec['ends_at']} (UTC). "
        "Discover no new work outside this window.",
        f"Permitted discovery sources: {sources}. Use no other source.",
        "",
        "How to work this queue:",
        "- Wait for a meaningful trigger: the one-time monitor wake, a human "
        "assignment, or the completion of other work. Do not poll sources "
        "and do not chase a utilization target; free capacity alone is not "
        "a reason to start work.",
        "- If an existing open issue already covers a finding, reuse it: "
        "link it here, work through it, and return the result to that "
        "issue. Do not open a duplicate.",
        "- If no tracker ticket exists, open a child issue under this queue "
        "(parentId set to this issue) with the evidence, choose a solution "
        "independently, verify delivery, and keep the queue open until the "
        "window ends.",
        "- If a finding is immaterial, decline it on this queue with the "
        "source and the reason, then wait for the next meaningful trigger. "
        "Schedule a new one-time monitor check only for a known event, "
        "never on a fixed cadence.",
    ]
    # Reporting changes queue instructions rather than Paperclip wake rules
    # (see docs/configuration.md). Re-check the issue_child_blocked wake
    # exception in Paperclip before altering the blocker instruction below.
    if reporting != "per_child":
        lines.extend(
            [
                "- A child finishing without a question does not by itself require "
                "a discovery pass.",
                "- Each child is the record of its outcome. In every child brief, tell "
                "workers to keep progress and results on their own task, not copy them "
                "to this queue. For blockers or requests for judgment, workers must "
                "immediately mark their own task blocked and state what they need. "
                "Paperclip wakes the lead with issue_child_blocked unless the task "
                "is waiting on a dependency.",
                "- Create a follow-up only when you must act on a result, never just "
                "to acknowledge or report it. A follow-up needs no summary entry or "
                "follow-up of its own. Record the decision it leads to instead. "
                "Do not request a wake, poll, schedule "
                "a check or create a task for reporting.",
            ]
        )
    if spec.get("materiality"):
        lines.append(f"- Materiality bar: {spec['materiality']}")
    if spec.get("instructions"):
        lines.append(f"- Further guidance: {spec['instructions']}")
    lines.append(_reporting_rule(reporting))
    lines.append("")
    return "\n".join(lines)


def default_execution_policy() -> dict[str, Any]:
    """Return Paperclip's baseline execution policy for a standing mission queue.

    Paperclip requires ``mode``, ``commentRequired``, and ``stages`` whenever
    ``executionPolicy`` carries a ``monitor`` wake (see ``control_plane/delivery/policy.py``
    and the Paperclip ``executionPolicy`` schema). ``mode="normal"`` keeps standard
    workflow transitions, ``commentRequired=True`` ensures decisions are recorded on
    the queue itself, and ``stages=[]`` skips pull-request review gates because a
    standing queue is a lead triage issue rather than a code change. Before changing
    these defaults, verify ``POST``/``PATCH`` acceptance and ``monitor`` arming on a
    live Paperclip instance.
    """
    return {"mode": "normal", "commentRequired": True, "stages": []}


def queue_payload(
    slug: str,
    spec: Mapping[str, Any],
    assignee_id: str,
    project_id: str | None,
    *,
    now: datetime | None = None,
) -> dict[str, Any]:
    """The POST body for a new standing queue.

    The monitor is one-time: ``nextCheckAt`` is the first meaningful
    trigger, not a schedule. Reconcile does not rewrite ``executionPolicy``
    after creation, except to re-arm the first check when a parked queue
    activates and no monitor survives on it, so a later apply cannot
    reset a check the lead has already handled.
    """
    status = "in_progress" if now is None or _active(spec, now) else "backlog"
    policy: dict[str, Any] = default_execution_policy()
    # Paperclip rejects a monitor on a backlog issue, and clears one when an
    # issue moves to backlog. Arm it only on creation in in_progress, and
    # only when the check is still in the future: a past check is never
    # armed, matching _activation_monitor on activation. When now is
    # unknown the caller has no clock to judge past-ness, so arm it.
    if status != "backlog" and (now is None or _parse_dt(spec["first_check_at"]) > now):
        policy["monitor"] = {
            "nextCheckAt": _zulu(spec["first_check_at"]),
            "notes": f"First meaningful discovery check for mission {slug}.",
        }
    payload: dict[str, Any] = {
        "title": spec["title"],
        "description": describe(slug, spec),
        "assigneeAgentId": assignee_id,
        "status": status,
        "priority": spec["priority"],
        "executionPolicy": policy,
    }
    if project_id is not None:
        payload["projectId"] = project_id
    return payload
