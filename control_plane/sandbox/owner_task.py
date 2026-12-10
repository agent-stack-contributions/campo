"""Give the sandbox team a task or a comment from its owner in Paperclip."""

import hashlib
import json
import os
import sys
from pathlib import Path
from typing import Any

from control_plane.sandbox import sync_review
from control_plane.sandbox.install import PRIVATE
from control_plane.sandbox.services import Api

# Long enough for a planning brief, short enough to keep a mistaken file out.
MAX_TEXT = 32_000
LEAD = "lead"


def agent(api: Api, managed: dict[str, Any], wanted: str) -> dict[str, Any]:
    """The team agent with this name, or the project lead for "lead"."""
    agents: list[dict[str, Any]] = api.call(
        f"/api/companies/{managed['companyId']}/agents"
    )
    active = [row for row in agents if row.get("status") != "terminated"]
    if wanted.casefold() == LEAD:
        lead = api.object(f"/api/projects/{managed['projectId']}")["leadAgentId"]
        active = [row for row in active if row["id"] == lead]
    else:
        active = [row for row in active if row["name"].casefold() == wanted.casefold()]
    if len(active) != 1:
        names = ", ".join(sorted(row["name"] for row in agents)) or "none"
        raise ValueError(f"No single team agent named {wanted}. Agents: {names}.")
    return active[0]


def create(
    api: Api, managed: dict[str, Any], to: str, title: str, body: str
) -> dict[str, Any]:
    assignee = agent(api, managed, to)
    digest = hashlib.sha256(
        json.dumps([assignee["id"], title, body]).encode()
    ).hexdigest()
    issue: dict[str, Any] = api.call(
        f"/api/companies/{managed['companyId']}/issues",
        {
            "title": title,
            "description": body,
            "projectId": managed["projectId"],
            "assigneeAgentId": assignee["id"],
            # Paperclip wakes the assignee for a todo task. A backlog task would
            # wait until someone moved it, which defeats sending a brief.
            "status": "todo",
            # Running the same command again returns the task it created
            # instead of a second copy. allowDuplicate turns off only
            # Paperclip's match on a recent open task's title.
            "idempotencyKey": f"campo-owner-task:{digest}",
            "allowDuplicate": True,
        },
    )
    if issue["projectId"] != managed["projectId"]:
        raise RuntimeError("The new task is outside the sandbox project.")
    return issue | {"assignee": assignee["name"]}


def comment(
    api: Api, managed: dict[str, Any], reference: str, body: str
) -> dict[str, Any]:
    issue: dict[str, Any] = api.object(f"/api/issues/{reference}")
    if issue.get("projectId") != managed["projectId"]:
        raise ValueError(f"{reference} is not a task in the sandbox project.")
    api.call(f"/api/issues/{issue['id']}/comments", {"body": body})
    return issue


def run(directory: Path, request: dict[str, Any]) -> str:
    body = str(request["body"]).strip()
    if not body or len(body) > MAX_TEXT:
        raise ValueError(f"Write a message of 1 to {MAX_TEXT} characters.")
    session = sync_review.owner(directory)
    if session is None:
        raise RuntimeError("This sandbox has no Paperclip team yet.")
    api, managed = session
    if request.get("issue"):
        issue = comment(api, managed, str(request["issue"]), body)
        return f"Commented on {issue['identifier']} as the owner."
    title = str(request["title"]).strip()
    if not title or len(title) > 200:
        raise ValueError("Give the task a title of 1 to 200 characters.")
    issue = create(api, managed, str(request["to"]), title, body)
    return f"Assigned {issue['identifier']} to {issue['assignee']}: {issue['title']}"


def main() -> None:
    os.umask(0o077)
    try:
        print(run(PRIVATE / "team", json.load(sys.stdin)))
    except (ValueError, RuntimeError) as error:
        sys.exit(f"Campo: {error}")


if __name__ == "__main__":
    main()
