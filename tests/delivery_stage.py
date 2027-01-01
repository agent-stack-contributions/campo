"""Paperclip review transitions shared by delivery and merge test boards."""

from control_plane.clients.http import ClientError


def transition(issue, body):
    previous = issue.get("executionPolicy")
    reviewing = issue.get("status") == "in_review"
    if "expectedExecutionPolicy" in body:
        assert set(body) == {"expectedExecutionPolicy", "executionPolicy"}
        if body["expectedExecutionPolicy"] != previous:
            raise ClientError("PATCH", issue["id"], 409)
        if reviewing:
            raise ClientError("PATCH", issue["id"], 422)
        body = {"executionPolicy": body["executionPolicy"]}
    issue.update(body)
    if reviewing and "executionPolicy" in body:
        # Verified against live Paperclip: clearing executionPolicy on an
        # in_review issue with a returnAssignee always bounces back to
        # in_progress on returnAssignee and ignores status/assigneeAgentId in
        # the same PATCH. Callers must clear first, then reassign to todo.
        issue["executionState"] = None
        if issue.get("returnAssignee"):
            issue.update(
                executionPolicy=body["executionPolicy"],
                status="in_progress",
                assigneeAgentId=issue["returnAssignee"],
            )
            return
    if body.get("status") != "done":
        return
    stages = (issue.get("executionPolicy") or {}).get("stages")
    if stages and not reviewing:
        participant = stages[0]["participants"][0]
        issue.update(
            status="in_review",
            assigneeAgentId=participant["agentId"],
            executionState={"status": "pending", "currentParticipant": participant},
        )
    else:
        issue["executionState"] = None
