"""Private ownership gate for pooled routing."""

import re
import sys
from collections.abc import Callable, Mapping
from typing import Any
from urllib.parse import quote

from control_plane import ownership as ownership_policy

Call = Callable[..., Any]
_SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


def action(
    api: Call,
    routing: Mapping[str, Any],
    issue: Mapping[str, Any],
    pool: str,
    *,
    refresh: bool = True,
) -> str | None:
    """Return a non-blocking skip action, or None when ownership allows routing."""
    if not routing.get("ownership"):
        return None
    policy = routing["ownership"]
    # The pool chooses who can review; it is not proof of team ownership.
    team = str(policy.get("team") or "")
    decision = None
    raw_id = issue.get("id")
    if refresh and raw_id:
        ident = str(raw_id).strip()
        if not ident or ".." in ident or not _SAFE_ID.fullmatch(ident):
            decision = ownership_policy.Decision(
                ownership_policy.UNCERTAIN,
                team,
                ("ownership_evidence_unavailable",),
                ("invalid_reference",),
            )
        else:
            try:
                fresh = api(f"/api/issues/{quote(ident, safe='')}")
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
