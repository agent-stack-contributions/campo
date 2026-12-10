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

from typing import Any

# The rule that keeps the author out of their own review.
NOT_CREATOR = "not_creator"
# The stage type Paperclip routes an `in_review` move through.
REVIEW = "review"
# The stage type that hands the work back to the author after a review.
REWORK = "rework"


def review_stage(assignee: str) -> dict[str, Any]:
    """The review stage that makes `in_review` legal for one head's task."""
    return {
        "type": REVIEW,
        "participants": [{"type": "agent", "agentId": assignee}],
    }


def rework_stage(assignee: str) -> dict[str, Any]:
    """The stage that returns a changes-requested head to its author."""
    return {
        "type": REWORK,
        "participants": [{"type": "agent", "agentId": assignee}],
    }


def review_policy(assignee: str, author: str = "") -> dict[str, Any]:
    """The two policy fields a review task needs, and nothing it does not."""
    stages = [review_stage(assignee)]
    if author and author != assignee:
        stages.append(rework_stage(author))
    return {
        "reviewPolicy": NOT_CREATOR,
        "executionPolicy": {"stages": stages},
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
