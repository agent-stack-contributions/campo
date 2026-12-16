"""Verify declarative Paperclip routines parse and reconcile idempotently."""

from typing import Any

import pytest

from control_plane.sandbox import routines


class FakePaperclip:
    def __init__(self) -> None:
        self.routines: dict[str, dict[str, Any]] = {}
        self.triggers: dict[str, dict[str, Any]] = {}
        self.calls: list[tuple[str, str]] = []
        self._seq = 0

    def __call__(self, path: str, body: Any = None, method: str | None = None) -> Any:
        verb = method or ("POST" if body is not None else "GET")
        self.calls.append((verb, path))
        if verb == "GET" and path.endswith("/routines"):
            return list(self.routines.values())
        if verb == "POST" and path.endswith("/routines"):
            self._seq += 1
            rid = f"rt-{self._seq}"
            row = {"id": rid, "triggers": [], **body}
            self.routines[rid] = row
            return row
        if verb == "GET" and "/routines/" in path:
            return self.routines[path.rsplit("/", 1)[-1]]
        if verb == "PATCH" and "/routines/" in path:
            rid = path.rsplit("/", 1)[-1]
            self.routines[rid].update(body)
            return self.routines[rid]
        if verb == "POST" and path.endswith("/triggers"):
            rid = path.split("/")[-2]
            self._seq += 1
            tid = f"tr-{self._seq}"
            trig = {"id": tid, **body}
            self.triggers[tid] = trig
            self.routines[rid]["triggers"].append(trig)
            return trig
        if verb == "PATCH" and "/routine-triggers/" in path:
            tid = path.rsplit("/", 1)[-1]
            self.triggers[tid].update(body)
            return self.triggers[tid]
        raise AssertionError(f"Unexpected call: {verb} {path}")


AGENTS = [
    {"id": "ag-lead", "metadata": {"campoIdentity": "lead", "campoRole": "lead"}},
    {"id": "ag-eval", "metadata": {"campoIdentity": "evaluator", "campoRole": "qa"}},
]


def test_parse_validates_routine_fields_and_defaults() -> None:
    parsed = routines.parse(
        {
            "routines": {
                "reassess-objective": {
                    "title": "Reassess open objective",
                    "assignee": "lead",
                    "cron": "*/30 * * * *",
                    "description": "Review best validated result.",
                }
            }
        }
    )
    entry = parsed["routines"]["reassess-objective"]
    assert entry["timezone"] == "UTC"
    assert entry["enabled"] is True
    assert entry["priority"] == "medium"
    assert entry["concurrency_policy"] == "coalesce_if_active"
    assert entry["catch_up_policy"] == "skip_missed"


def test_parse_rejects_invalid_cron_and_policy() -> None:
    with pytest.raises(ValueError, match="5-field cron"):
        routines.parse(
            {
                "routines": {
                    "bad": {"title": "Bad", "assignee": "lead", "cron": "every 30m"}
                }
            }
        )
    with pytest.raises(ValueError, match="concurrency_policy"):
        routines.parse(
            {
                "routines": {
                    "bad": {
                        "title": "Bad",
                        "assignee": "lead",
                        "cron": "*/30 * * * *",
                        "concurrency_policy": "invalid",
                    }
                }
            }
        )


def test_reconcile_is_idempotent_updates_schedule_and_pauses_removed() -> None:
    pc = FakePaperclip()
    # Pre-existing user routine (no campo marker) must never be touched.
    pc.routines["user-1"] = {
        "id": "user-1",
        "title": "Manual user routine",
        "description": "Created by hand in Paperclip",
        "status": "active",
        "triggers": [],
    }
    declared = routines.parse(
        {
            "routines": {
                "reassess": {
                    "title": "Reassess objective",
                    "assignee": "lead",
                    "cron": "*/30 * * * *",
                    "description": "Check whether a better approach fits.",
                }
            }
        }
    )["routines"]

    assert routines.reconcile(pc, "co-1", declared, AGENTS) == {"reassess": "created"}
    assert len(pc.routines) == 2
    assert len(pc.triggers) == 1

    # Second apply with identical config creates zero duplicates and makes no writes.
    assert routines.reconcile(pc, "co-1", declared, AGENTS) == {"reassess": "unchanged"}
    assert len(pc.routines) == 2
    assert len(pc.triggers) == 1

    # Changing the cron updates the existing trigger in place.
    declared["reassess"]["cron"] = "0 * * * *"
    assert routines.reconcile(pc, "co-1", declared, AGENTS) == {"reassess": "updated"}
    assert len(pc.triggers) == 1
    assert next(iter(pc.triggers.values()))["cronExpression"] == "0 * * * *"

    # Removing the routine from YAML pauses it and leaves the user routine active.
    assert routines.reconcile(pc, "co-1", {}, AGENTS) == {"reassess": "paused"}
    managed = next(r for r in pc.routines.values() if r["id"] != "user-1")
    assert managed["status"] == "paused"
    assert pc.routines["user-1"]["status"] == "active"
