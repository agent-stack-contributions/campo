"""Retry guarded closes using the existing merge record, not a local queue."""

import re
from typing import TYPE_CHECKING, Any

from control_plane.clients.forgejo import ForgejoClient
from control_plane.clients.paperclip import Call
from control_plane.delivery import board, closing, recognition, states

if TYPE_CHECKING:
    from control_plane.delivery.merge import Conf


# Isolate transport failures and malformed API rows at each retry boundary.
_RETRY_ERRORS = (RuntimeError, OSError, ValueError, AttributeError, TypeError, KeyError)


def _recorded_merge(
    forge: ForgejoClient, api: Call, conf: "Conf", tracker_id: str
) -> bool:
    tracker = api(f"/api/issues/{tracker_id}")
    prefix = re.escape(recognition.TRACKER_PREFIX)
    match = re.match(
        rf"{prefix}([0-9]+) of `{re.escape(conf.slug)}`\.",
        str(tracker.get("description") or ""),
    )
    if not match or tracker.get("projectId") != conf.project_id:
        return False
    number = int(match[1])
    notes = api(f"/api/issues/{tracker_id}/comments") or []
    marker = re.compile(rf"<!-- campo:delivery:PR-{number}@([0-9a-f]{{40}}):merged -->")
    recorded = {
        hit[1] for note in notes if (hit := marker.search(str(note.get("body") or "")))
    }
    if not recorded:
        return False
    pull = forge.call(f"/repos/{conf.slug}/pulls/{number}")
    return pull.get("merged") is True and states.head_of(pull) in recorded


def _by_tracker(
    rows: list[dict[str, Any]], project: str
) -> dict[str, list[dict[str, Any]]]:
    groups: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        if row.get("projectId") != project or row.get("status") in states.DONE:
            continue
        if not isinstance(row.get("id"), str) or not row["id"]:
            raise ValueError("Missing issue ID in retry listing")
        if recognition.is_tracker(row):
            groups.setdefault(row["id"], []).append(row)
        elif row.get("parentId") and (
            recognition.is_review_task(row) or recognition.has_review_title(row)
        ):
            groups.setdefault(row["parentId"], []).append(row)
    return groups


def retry_closes(forge: ForgejoClient, api: Call, conf: "Conf") -> dict[str, str]:
    """An open review may outlive both its tracker and the open-PR listing."""
    try:
        rows = board.list_issues(
            api,
            conf.company_id,
            {
                "projectId": conf.project_id,
                "status": "backlog,todo,in_progress,in_review,blocked",
                "sortField": "id",
                "sortDir": "asc",
            },
        )
        groups = _by_tracker(rows, conf.project_id)
    except _RETRY_ERRORS as error:
        return {"retry": f"failed: {error}"}
    failures = {}
    for tracker_id, issues in groups.items():
        try:
            if not _recorded_merge(forge, api, conf, tracker_id):
                continue
        except _RETRY_ERRORS as error:
            failures[f"retry:{tracker_id}"] = f"failed: {error}"
            continue
        for issue in issues:
            try:
                closing.finish(api, issue)
            except _RETRY_ERRORS as error:
                failures["retry:" + issue["id"]] = f"failed: {error}"
    return failures
