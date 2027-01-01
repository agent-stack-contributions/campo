"""Close delivery tasks that are terminal, even with a pending review stage."""

from typing import Any

from control_plane.delivery import guards, states


def finish(api: Any, issue: dict[str, Any]) -> dict[str, Any]:
    """Close without entering a stale stage or returning its reviewer to the author."""
    if issue.get("status") in states.DONE:
        return issue
    url = f"/api/issues/{issue['id']}"
    current = api(url)
    if current["status"] in states.DONE:
        return dict(current)
    patch: dict[str, Any] = {"status": "done"}
    # Live Paperclip closes an `in_review` issue on `{"status": "done"}` alone
    # (clearing `executionPolicy` during `in_review` bounces back to
    # `in_progress` on `returnAssignee`). On non-`in_review` issues carrying a
    # review stage, sending `{"status": "done"}` alone bounces into `in_review`
    # instead of closing, so `executionPolicy: None` must accompany `done`.
    if current["status"] != "in_review":
        patch["executionPolicy"] = None
    if not guards.idle(api, current, "close"):
        return dict(current)
    updated = api(url, patch, "PATCH")
    if not isinstance(updated, dict) or updated.get("status") not in states.DONE:
        raise RuntimeError(f"Paperclip did not close issue {issue['id']}.")
    return updated
