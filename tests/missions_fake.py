"""Shared fake Paperclip and spec builder for the mission queue tests."""

from datetime import UTC, datetime
from typing import Any

NOW = datetime(2030, 1, 15, tzinfo=UTC)

AGENTS = [
    {"id": "ag-lead", "metadata": {"campoIdentity": "lead", "campoRole": "lead"}},
    {"id": "ag-eval", "metadata": {"campoIdentity": "evaluator", "campoRole": "qa"}},
]


class FakePaperclip:
    def __init__(self, *, truncate: int | None = None) -> None:
        self.issues: dict[str, dict[str, Any]] = {}
        self.calls: list[tuple[str, str]] = []
        self._seq = 0
        self.truncate = truncate

    def _check_monitor(self, body: Any, existing: Any = None) -> None:
        """Enforce the Paperclip monitor rules the real API enforces.

        Judged on the resulting issue (existing row plus PATCH body), as
        Paperclip's issueAllowsMonitor does: an agent assignee, no user
        assignee, and a status in in_progress or in_review.
        """
        policy = body.get("executionPolicy") if isinstance(body, dict) else None
        monitor = policy.get("monitor") if isinstance(policy, dict) else None
        if not isinstance(monitor, dict):
            return
        merged = {**(existing if isinstance(existing, dict) else {}), **body}
        if not str(monitor.get("nextCheckAt", "")).endswith("Z"):
            raise AssertionError("422: monitor nextCheckAt must use the Z form")
        if (
            merged.get("status") not in {"in_progress", "in_review"}
            or merged.get("assigneeUserId")
            or not merged.get("assigneeAgentId")
        ):
            raise AssertionError(
                "422: Monitor can only be scheduled on issues assigned to an "
                "agent in in_progress or in_review"
            )

    def __call__(self, path: str, body: Any = None, method: str | None = None) -> Any:
        verb = method or ("POST" if body is not None else "GET")
        self.calls.append((verb, path))
        if verb == "GET" and "/issues?" in path:
            params = dict(
                part.split("=", 1) for part in path.split("?", 1)[1].split("&")
            )
            rows = sorted(self.issues.values(), key=lambda r: r["id"])
            offset, limit = int(params["offset"]), int(params["limit"])
            page = rows[offset : offset + limit]
            if self.truncate is not None:
                page = [
                    {**r, "description": r.get("description", "")[: self.truncate]}
                    if isinstance(r.get("description"), str)
                    else r
                    for r in page
                ]
            return page
        if verb == "GET" and path.startswith("/api/issues/"):
            return self.issues[path.rsplit("/", 1)[-1]]
        if verb == "POST" and path.endswith("/issues"):
            self._check_monitor(body)
            self._seq += 1
            row = {"id": f"iss-{self._seq}", **body}
            self.issues[row["id"]] = row
            return row
        if verb == "PATCH" and path.startswith("/api/issues/"):
            row = self.issues[path.rsplit("/", 1)[-1]]
            self._check_monitor(body, row)
            row.update(body)
            # Paperclip clears a monitor when an issue moves to backlog.
            if body.get("status") == "backlog" and isinstance(
                row.get("executionPolicy"), dict
            ):
                row["executionPolicy"].pop("monitor", None)
            return row
        raise AssertionError(f"Unexpected call: {verb} {path}")


def spec(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "title": "Reporting accuracy",
        "outcome": "Exports match the source data",
        "sources": ["operational_evidence", "user_feedback"],
        "starts_at": "2030-01-01T00:00:00Z",
        "ends_at": "2030-03-01T00:00:00Z",
        "first_check_at": "2030-01-02T00:00:00Z",
    }
    base.update(overrides)
    return {"reporting": base}
