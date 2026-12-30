"""Private ownership gate for pooled routing."""

import sys
from collections.abc import Callable, Mapping
from typing import Any

from control_plane import ownership as ownership_policy

Call = Callable[..., Any]


def action(
    api: Call,
    routing: Mapping[str, Any],
    issue: Mapping[str, Any],
    pool: str,
    *,
    refresh: bool = True,
) -> str | None:
    """Return a non-blocking skip action, or None when ownership allows routing."""
    if routing.get("ownership") is None:
        return None
    policy = routing["ownership"]
    # The pool chooses who can review; it is not proof of team ownership.
    team = str(policy.get("team") or "") if isinstance(policy, Mapping) else ""
    decision = None
    raw_id = issue.get("id")
    if refresh and raw_id is not None and raw_id != "":
        safe_path = ownership_policy.issue_path(raw_id)
        if safe_path is None:
            decision = ownership_policy.Decision(
                ownership_policy.UNCERTAIN,
                team,
                ("ownership_evidence_unavailable",),
                ("invalid_reference",),
            )
        else:
            try:
                fresh = api(safe_path)
                if not isinstance(fresh, Mapping):
                    raise ValueError("Paperclip issue read did not return an object")
                issue = fresh
            except Exception:
                # Do not let an incomplete list row reach a routing write while
                # the full issue is unavailable.
                decision = ownership_policy.Decision(
                    ownership_policy.UNCERTAIN,
                    team,
                    ("ownership_evidence_unavailable",),
                    ("issue",),
                )
    if decision is None:
        decision = ownership_policy.check(api, policy, issue, team)
    if decision.status == ownership_policy.ALLOW:
        return None
    identifier = issue.get("identifier") or issue.get("id") or "unknown"
    # Keep another team's initiative out of public routing comments.
    print(f"ownership:{identifier} {decision.private()}", file=sys.stderr)
    reasons = ",".join(decision.reasons) or decision.status
    return f"ownership:{decision.status}:{reasons}"
