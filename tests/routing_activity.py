"""Paperclip activity-aware routing test double."""

from typing import Any

from tests import test_routing_router as router_tests


class ActivityDesk(router_tests.Desk):
    """Record the issue activity that recovery uses as evidence."""

    def __init__(self, agents, issues, runs=()):
        super().__init__(agents, issues, runs)
        self.activity: list[dict[str, Any]] = []

    def record_activity(self, issue, action, details):
        row = {
            "action": action,
            "actorType": "system",
            "actorId": "campo-router",
            "companyId": "co",
            "entityType": "issue",
            "entityId": issue["id"],
            "createdAt": router_tests.stamp(self.clock),
            "details": details,
        }
        self.activity.insert(0, row)

    def __call__(self, path, body=None, method=None):
        if path.endswith("/activity") and body is None:
            return self.activity
        if method != "PATCH":
            return super().__call__(path, body, method)
        issue_id = path.rstrip("/").rsplit("/", 1)[-1]
        previous = self.issues[issue_id].get("assigneeAgentId")
        result = super().__call__(path, body, method)
        if (
            isinstance(body, dict)
            and "assigneeAgentId" in body
            and previous != body["assigneeAgentId"]
        ):
            self.record_activity(
                self.issues[issue_id],
                "issue.updated",
                {
                    "changes": {
                        "assigneeAgentId": {
                            "from": previous,
                            "to": body["assigneeAgentId"],
                        }
                    }
                },
            )
        return result

    def comment(self, issue, body):
        row = super().comment(issue, body)
        if body is not None:
            row["id"] = f"comment-{len(self.comments.get(issue, []))}"
            self.record_activity(
                self.issues[issue],
                "issue.comment_added",
                {"commentId": row["id"], "bodySnippet": row["body"]},
            )
        return row
