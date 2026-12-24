"""Close delivery tasks that are terminal, even with a pending review stage."""

from typing import Any

from control_plane.delivery import states


def finish(api: Any, issue: dict[str, Any]) -> dict[str, Any]:
    """Close a terminal task, clearing a pending review stage only if Paperclip keeps it open.

    An issue carrying a review stage is moved to `in_review` by Paperclip when a
    client asks for `done` while the stage is pending (and `canAutoSkipPendingStage`
    does not apply to Campo trackers). Sending `executionPolicy: null` with the
    status removes that stage for this one finished issue; it never touches the
    review stages on ordinary work. A board-actor caller may close the issue on
    the first PATCH without this fallback.
    """
    if issue.get("status") in states.DONE:
        return issue
    url = f"/api/issues/{issue['id']}"
    updated = api(url, {"status": "done"}, "PATCH")
    if isinstance(updated, dict) and updated.get("status") in states.DONE:
        return updated
    # Clearing the stage on an issue that is already `in_review` and has a
    # return assignee parks it back in `in_progress`; a final `done` settles it.
    for _ in range(2):
        updated = api(url, {"status": "done", "executionPolicy": None}, "PATCH")
        if isinstance(updated, dict) and updated.get("status") in states.DONE:
            return updated
    raise RuntimeError(
        f"Paperclip did not close issue {issue['id']} after its review stage was cleared."
    )
