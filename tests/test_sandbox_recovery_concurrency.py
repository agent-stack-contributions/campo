"""Keep the recovery report fast when Paperclip has many open tasks."""

import time
from threading import Lock
from typing import Any, cast
from urllib.parse import parse_qs, urlsplit

from control_plane.sandbox import recovery
from control_plane.sandbox.services import Api


class SlowPaperclip:
    """A paged issue list with a slow single-issue read."""

    def __init__(self, count: int) -> None:
        self.reads = 0
        self.lock = Lock()
        self.issues = [
            {
                "id": f"issue-{index}",
                "identifier": f"ONE-{index}",
                "status": "in_progress",
                "executionBlocker": None,
            }
            for index in range(count)
        ]

    def call(self, path: str) -> Any:
        if path == "/api/companies":
            return [{"id": "company", "issuePrefix": "ONE"}]
        query = parse_qs(urlsplit(path).query)
        limit = int(query.get("limit", ["100"])[0])
        offset = int(query.get("offset", ["0"])[0])
        return self.issues[offset : offset + limit]

    def object(self, path: str) -> dict[str, Any]:
        with self.lock:
            self.reads += 1
        time.sleep(0.05)
        if path.endswith("/recovery-actions"):
            return {"active": None}
        issue_id = path.rsplit("/", 1)[-1]
        blocker = (
            {"cause": recovery.CAUSE, "runId": "run-held"}
            if issue_id == f"issue-{len(self.issues) - 1}"
            else None
        )
        return {"status": "in_progress", "executionBlocker": blocker}


def test_many_open_tasks_stay_below_report_limit() -> None:
    slow = SlowPaperclip(400)
    api = cast(Api, slow)
    started = time.monotonic()
    lines = list(recovery.pending(api, "https://board.example.test"))
    elapsed = time.monotonic() - started

    # Two slow reads per task take about 40 seconds sequentially.
    assert elapsed < 10
    assert slow.reads == 800
    assert len(lines) == 1
    assert "ONE-399" in lines[0]
    assert "run run-held" in lines[0]
