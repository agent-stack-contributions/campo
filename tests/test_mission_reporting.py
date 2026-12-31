"""Check mission reporting defaults, validation and rendered rules."""

from copy import deepcopy
from pathlib import Path
from typing import Any

import pytest

from control_plane.sandbox import missions
from tests.missions_fake import AGENTS, NOW, FakePaperclip, spec


def _entry(**overrides: Any) -> dict[str, Any]:
    entry = missions.parse({"missions": spec(**overrides)})["missions"]["reporting"]
    assert isinstance(entry, dict)
    return entry


def test_per_child_is_the_unchanged_default() -> None:
    default = _entry()
    assert default["reporting"] == "per_child"
    legacy = spec()["reporting"]
    assert "reporting" not in legacy
    expected = (Path(__file__).parent / "fixtures/mission_per_child.txt").read_bytes()
    for entry in (legacy, default, _entry(reporting="per_child")):
        assert missions.describe("reporting", entry).encode() == expected


@pytest.mark.parametrize("value", [None, False, [], "daily", " batched"])
def test_invalid_reporting(value: object) -> None:
    with pytest.raises(
        ValueError, match=r"missions\.reporting\.reporting must be one of"
    ):
        _entry(reporting=value)


@pytest.mark.parametrize("mode", ["batched", "decisions_only"])
def test_reporting_rules(mode: str) -> None:
    body = missions.describe("reporting", _entry(reporting=mode))
    assert "When a child finishes, record" not in body
    assert "link it here" in body
    assert "decline it on this queue" in body
    assert "keep progress and results on their own task" in body
    assert "Linking a reused issue and declining an immaterial finding" in body
    assert "immediately mark their own task blocked and state what they need" in body
    assert "issue_child_blocked unless the task is waiting on a dependency" in body
    assert "does not by itself require a discovery pass" in body
    assert "no summary entry or follow-up of its own" in body
    assert "same question or used the same data" in body
    assert "with each other and with earlier children" in body
    assert "never just to acknowledge or report it" in body
    assert "Do not request a wake, poll, schedule a check or create a task" in body
    assert (
        "continue, combine, switch approach, involve another specialty or stop" in body
    )
    if mode == "batched":
        assert "finished children and linked issues that no earlier summary" in body
        assert "queue links to. Link each one. Skip empty batches" in body
        assert "once per batch" in body
    else:
        assert "only when you make or change a decision" in body
        assert "no question needs no acknowledgement" in body
        assert "when recording a decision" in body
        assert "assignment or review turn" in body
        assert "post one summary" not in body


@pytest.mark.parametrize("mode", ["batched", "decisions_only"])
@pytest.mark.parametrize("status", ["in_progress", "blocked"])
def test_reporting_change_only_updates_description(mode: str, status: str) -> None:
    pc = FakePaperclip()
    declared = missions.parse({"missions": spec()})["missions"]
    missions.reconcile(pc, "co-1", declared, AGENTS, now=NOW)
    queue = next(iter(pc.issues.values()))
    if status == "blocked":
        queue.update(status=status, blockedByIssueIds=["hold"])
        queue.setdefault("executionPolicy", {}).pop("monitor", None)
    assert queue["status"] == status
    pc.issues["child"] = {"id": "child", "parentId": queue["id"], "status": "done"}
    expected = deepcopy(pc.issues)
    updated = missions.parse({"missions": spec(reporting=mode)})["missions"]
    expected[queue["id"]]["description"] = missions.describe(
        "reporting", updated["reporting"]
    )
    pc.calls.clear()
    for _ in range(2):
        missions.reconcile(pc, "co-1", updated, AGENTS, now=NOW)
        assert pc.issues == expected
        assert [c for c in pc.calls if c[0] != "GET"] == [
            ("PATCH", "/api/issues/" + queue["id"])
        ]


def test_unknown_reporting_mode_falls_back_consistently_to_per_child() -> None:
    entry = _entry()
    entry["reporting"] = "future_mode"
    expected = (Path(__file__).parent / "fixtures/mission_per_child.txt").read_bytes()
    assert missions.describe("reporting", entry).encode() == expected
