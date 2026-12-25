"""Ask the sandbox team in Paperclip to review a repository sync."""

import json
from pathlib import Path
from typing import Any

from control_plane.sandbox import team
from control_plane.sandbox.services import Api

DONE = ("done", "cancelled")


def owner(directory: Path) -> tuple[Api, dict[str, Any]] | None:
    """The owner's Paperclip session, or None when no team manages the repository."""
    policy = directory / team.POLICY
    if not policy.is_file():
        return None
    managed: dict[str, Any] = json.loads(policy.read_text())
    return team.paperclip_owner(directory, managed), managed


def request(
    directory: Path, alias: str, pull: dict[str, Any], base: str, head: str
) -> dict[str, Any] | None:
    """Assign the lead one task per sync revision. Repeated runs return the same task."""
    session = owner(directory)
    if session is None:
        return None
    api, managed = session
    project = api.object(f"/api/projects/{managed['projectId']}")
    report = pull.get("join_report", "")
    change = (
        f"join incoming history into `main` of `{alias}` (now `{base}`) with the "
        f"joining commit `{head}`"
        if report
        else f"fast-forward `main` of `{alias}` from `{base}` to `{head}`"
    )
    issue: dict[str, Any] = api.call(
        f"/api/companies/{managed['companyId']}/issues",
        {
            "title": f"Review the {alias} sync to {head[:12]}",
            "description": (
                f"The owner proposes to {change} with Forgejo pull request "
                f"#{pull['number']}. The incoming commits come from the owner's own "
                "checkout outside the sandbox.\n\n"
                "Review the pull request in Forgejo, or ask a teammate to. "
                "Approve it or request changes there. Don't merge it: the owner's "
                "next `campo sandbox repo sync` merges an approved pull request and "
                "records the new base. Note anything the team should act on after "
                "the update." + (f"\n\n{report}" if report else "")
            ),
            "projectId": managed["projectId"],
            "assigneeAgentId": project["leadAgentId"],
            "status": "todo",
            # Paperclip returns the original issue for a known idempotency key, so
            # a rerun for this revision gets the same task. allowDuplicate turns
            # off only Paperclip's other match, on a recent open issue's title, so
            # the key alone decides which task a sync reuses.
            "idempotencyKey": f"campo-repo-sync:{alias}:{head}",
            "allowDuplicate": True,
        },
    )
    if issue["projectId"] != managed["projectId"]:
        raise RuntimeError("The sync review task is outside the sandbox project.")
    return issue


def complete(
    directory: Path, issue: dict[str, Any], pull: dict[str, Any], head: str
) -> None:
    """Record the merge on the review task and close it."""
    session = owner(directory)
    if session is None or issue["status"] in DONE:
        return
    api, _ = session
    api.call(
        f"/api/issues/{issue['id']}/comments",
        {
            "body": f"Merged pull request #{pull['number']}. `main` is now `{head}`.",
        },
    )
    api.call(f"/api/issues/{issue['id']}", {"status": "done"}, method="PATCH")
