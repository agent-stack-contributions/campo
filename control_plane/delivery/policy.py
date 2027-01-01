"""The Paperclip review stage, and the two policies that make `in_review` legal.

Paperclip refuses `PATCH /api/issues/{id}` to `in_review` with
`422 {"error":"No eligible review participant is configured for this issue"}`
until the issue declares who may review it. Two fields do that, and both must be
on the issue *before* it moves:

* `executionPolicy.stages` names the review stage and its participants, so the
  platform has an eligible reviewer to route the transition to. A stage whose only
  participant is the issue's own creator is still no stage, so the participant
  must be the reviewer of this head and never the author;
* `reviewPolicy` names the rule for who may take that stage. Paperclip accepts the
  rule as a bare string only -- the object form `{"policy": "not_creator"}` is
  rejected -- and `not_creator` keeps the author out of their own review.

Both live here so the reconciler, the docs and the tests agree on one shape.
"""

import fnmatch
import json
import re
from pathlib import Path
from typing import Any

from control_plane.clients.http import ClientError
from control_plane.clients.paperclip import Call
from control_plane.delivery import guards, recognition, states

# ADR-001 decision 2: only the owner may land a change to these paths.
OWNER_GATED = (
    ".forgejo/**",
    "config/catalog/**",
    "qualification/quality/**",
    "mise.toml",
    "pyproject.toml",
    "deploy/**",
)

# The rule that keeps the author out of their own review.
NOT_CREATOR = "not_creator"
# The stage type Paperclip routes an `in_review` move through.
REVIEW = "review"


def review_stage(assignee: str) -> dict[str, Any]:
    """The review stage that makes `in_review` legal for one head's task."""
    return {
        "type": REVIEW,
        "participants": [{"type": "agent", "agentId": assignee}],
    }


def review_policy(assignee: str, author: str = "") -> dict[str, Any]:
    """The two policy fields a review task needs, and nothing it does not.

    Paperclip's `executionPolicy.stages[].type` schema only accepts `"review"` or
    `"approval"` (it rejects `"rework"` with HTTP 400); rework handoff happens by
    reassigning the task back to the author, not via a separate stage type.
    """
    _ = author
    return {
        "reviewPolicy": NOT_CREATOR,
        "executionPolicy": {"stages": [review_stage(assignee)]},
    }


def stages(reviewer_agent_id: str) -> dict[str, Any]:
    """The stage list an issue needs to reach `in_review` without a 422.

    This is the shape the signed-off contract names `review_policy(reviewer_agent_id)`.
    That name already belongs to `review_policy` below, which builds the two fields
    of a head's review task, so the issue-level helper is named for what it returns.
    Paperclip has no project-level default, so every Campo creation path stamps this
    onto the issue it creates, and `board.backfill` does the same for the issues that
    predate the rule.
    """
    return {"stages": [review_stage(reviewer_agent_id)]}


def default_policy(reviewer_agent_id: str) -> dict[str, Any]:
    """Both policy fields a backfilled issue needs to reach `in_review`."""
    return {
        "reviewPolicy": NOT_CREATOR,
        "executionPolicy": stages(reviewer_agent_id),
    }


def has_reviewer_besides(execution_policy: Any, assignee: str) -> bool:
    """Whether a stage names someone other than the issue's own assignee.

    Paperclip leaves the assignee out when it picks a reviewer, so a stage that
    names only them still answers 422.
    """
    found = (execution_policy or {}).get("stages") or []
    return any(
        participant.get("agentId") != assignee or participant.get("type") != "agent"
        for stage in found
        for participant in stage.get("participants") or []
    )


def missing_policy(issue: dict[str, Any], who: str) -> dict[str, Any]:
    """The policy fields one issue still needs before it can move to `in_review`."""
    wanted = default_policy(who)
    if has_reviewer_besides(
        issue.get("executionPolicy"), str(issue.get("assigneeAgentId") or "")
    ):
        del wanted["executionPolicy"]
    if issue.get("reviewPolicy"):
        del wanted["reviewPolicy"]
    return wanted


def glob_regex(glob: str) -> str:
    """The anchored regular expression Forgejo's CODEOWNERS reads for one glob.

    Forgejo matches CODEOWNERS patterns as regular expressions, not gitignore
    globs, so `docs/**` has to be written `^docs/.*`.
    """
    if glob.endswith("/**"):
        return "^" + re.escape(glob[:-3]) + "/.*"
    return "^" + re.escape(glob) + "$"


def gated(path: str, globs: tuple[str, ...] = OWNER_GATED) -> bool:
    """Whether a repository path is owner-gated. `dir/**` covers everything below."""
    clean = path.lstrip("/")
    for glob in globs:
        if glob.endswith("/**"):
            if clean.startswith(glob[:-2]):
                return True
        elif fnmatch.fnmatchcase(clean, glob):
            return True
    return False


def touched(
    files: list[dict[str, Any]], globs: tuple[str, ...] = OWNER_GATED
) -> list[str]:
    """The owner-gated paths a pull request changes: new and old path of a rename."""
    found: list[str] = []
    for row in files:
        for name in (row.get("filename"), row.get("previous_filename")):
            if name and gated(str(name), globs) and str(name) not in found:
                found.append(str(name))
    return found


def owner_gated_from(path: str) -> tuple[str, ...]:
    """The operator's owner-gated globs, read from the sandbox's mode-600 file.

    `delivery.owner_gated` names the paths only the owner may merge, so a project
    can gate its own lock file. The list can be long and `_argument` rejects `*`,
    so it arrives as JSON rather than on the command line. A missing or malformed
    file is an error: silently falling back to Campo's own list would stop gating
    the project's dependency lock. `.forgejo/**` is always gated, whatever the
    file says, because it holds the workflow that chooses the check command.
    """
    globs = json.loads(Path(path).read_text())
    if not isinstance(globs, list) or not all(
        isinstance(glob, str) and glob for glob in globs
    ):
        raise ValueError(f"{path} must be a JSON list of path globs")
    if OWNER_GATED[0] not in globs:
        return (OWNER_GATED[0], *globs)
    return tuple(globs)


def pending(issue: dict[str, Any]) -> bool:
    return (issue.get("executionState") or {}).get("status") == "pending"


def stamp(api: Call, current: dict[str, Any], reviewer: str, lead: str) -> bool:
    if current.get("status") in states.DONE or recognition.is_pause(current):
        return False
    if current.get("status") == "in_review" or pending(current):
        guards.defer(current, "backfill", "stage-active")
        return False
    assignee = str(current.get("assigneeAgentId") or "")
    who = lead if reviewer and assignee == reviewer else reviewer
    if not who or who == assignee:
        return False
    missing = missing_policy(current, who)
    path = f"/api/issues/{current['id']}"
    if "executionPolicy" in missing:
        expected = current.get("executionPolicy")
        if not guards.idle(api, current, "backfill"):
            return False
        # Paperclip accepts only this pair and rejects implicit stage handoffs.
        try:
            api(
                path,
                {
                    "executionPolicy": missing["executionPolicy"],
                    "expectedExecutionPolicy": expected,
                },
                "PATCH",
            )
        except ClientError as error:
            if error.status not in (409, 422):
                raise
            guards.defer(current, "backfill", f"policy-guard-{error.status}")
            return False
    if "reviewPolicy" in missing:
        if not guards.idle(api, current, "backfill"):
            return "executionPolicy" in missing
        api(path, {"reviewPolicy": missing["reviewPolicy"]}, "PATCH")
    return bool(missing)
