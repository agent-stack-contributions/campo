"""Regression tests for standing mission reconciliation and lifecycle edge cases."""

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from control_plane.sandbox import missions
from tests.missions_fake import AGENTS, NOW, FakePaperclip, spec


def _declared(**overrides: Any) -> dict[str, Any]:
    parsed = missions.parse({"missions": spec(**overrides)})
    missions_map = parsed.get("missions")
    assert isinstance(missions_map, dict)
    return missions_map


def _create(pc: FakePaperclip, **overrides: Any) -> dict[str, Any]:
    declared = _declared(**overrides)
    # Create before first_check_at so the monitor arms (a past check is
    # never armed, on creation or activation).
    assert missions.reconcile(
        pc, "co-1", declared, AGENTS, now=datetime(2030, 1, 1, tzinfo=UTC)
    ) == {"reporting": "created"}
    return next(r for r in pc.issues.values() if missions.slug_from(r) == "reporting")


def test_first_check_at_must_be_strictly_before_ends_at() -> None:
    # The window is half-open (starts_at <= now < ends_at), so a check at
    # exactly ends_at would never fall inside the active window.
    with pytest.raises(ValueError, match="inside the active window"):
        missions.parse({"missions": spec(first_check_at="2030-03-01T00:00:00Z")})
    parsed = missions.parse({"missions": spec(first_check_at="2030-02-28T23:59:59Z")})
    assert parsed["missions"]["reporting"]["first_check_at"] == "2030-02-28T23:59:59Z"


def test_creation_does_not_arm_a_past_first_check() -> None:
    # Same rule as _activation_monitor: a past check is never armed, on
    # creation any more than on activation.
    pc = FakePaperclip()
    assert missions.reconcile(pc, "co-1", _declared(), AGENTS, now=NOW) == {
        "reporting": "created"
    }
    queue = next(r for r in pc.issues.values() if missions.slug_from(r) == "reporting")
    assert queue["status"] == "in_progress"
    assert "monitor" not in queue["executionPolicy"]
    # A future check still arms on creation.
    pc2 = FakePaperclip()
    missions.reconcile(
        pc2, "co-1", _declared(), AGENTS, now=datetime(2030, 1, 1, tzinfo=UTC)
    )
    queue2 = next(
        r for r in pc2.issues.values() if missions.slug_from(r) == "reporting"
    )
    assert queue2["executionPolicy"]["monitor"]["nextCheckAt"] == "2030-01-02T00:00:00Z"


def test_marker_matches_only_declared_slugs() -> None:
    assert missions.slug_from(
        {"description": "<!-- campo:mission:reporting-1 -->"}
    ) == ("reporting-1")
    assert missions.slug_from(
        {"description": "<!-- campo:mission:a" + "b" * 62 + " -->"}
    ) == ("a" + "b" * 62)
    # Underscores and 64 characters can never be declared slugs.
    assert (
        missions.slug_from({"description": "<!-- campo:mission:my_mission -->"}) is None
    )
    assert (
        missions.slug_from({"description": "<!-- campo:mission:" + "a" * 64 + " -->"})
        is None
    )


def test_duplicate_markers_are_parked_not_ignored() -> None:
    pc = FakePaperclip()
    body = missions.describe("reporting", _declared()["reporting"])
    for issue_id in ("dup-1", "dup-2"):
        pc.issues[issue_id] = {
            "id": issue_id,
            "title": "Reporting accuracy",
            "description": body,
            "status": "in_progress",
            "priority": "medium",
            "assigneeAgentId": "ag-lead",
        }
    assert missions.reconcile(pc, "co-1", _declared(), AGENTS, now=NOW) == {
        "reporting": "unchanged"
    }
    assert len(pc.issues) == 2
    statuses = sorted(r["status"] for r in pc.issues.values())
    assert statuses == ["backlog", "in_progress"]


def _page_stub(full_pages: int, last_page_size: int) -> Any:
    def api(path: str, body: Any = None, method: str | None = None) -> Any:
        offset = int(path.rsplit("offset=", 1)[-1])
        if offset < full_pages * 100:
            return [{"id": f"iss-{offset + i}"} for i in range(100)]
        return [{"id": f"iss-{offset + i}"} for i in range(last_page_size)]

    return api


def test_list_issues_fails_loudly_at_the_pagination_cap() -> None:
    with pytest.raises(RuntimeError, match="pagination cap"):
        missions._list_issues(_page_stub(100, 100), "co-1")
    # Just past the cap the next page is short and the list ends cleanly.
    assert len(missions._list_issues(_page_stub(99, 99), "co-1")) == 9999


def test_apply_guest_marker_survives_partial_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from control_plane.sandbox import install, team

    private = tmp_path / "private"
    directory = private / "team"
    directory.mkdir(parents=True)
    (directory / team.POLICY).write_text('{"companyId": "co-1", "projectId": "proj-1"}')
    pc = FakePaperclip()
    posts = {"count": 0}

    class FlakyApi:
        def call(
            self, path: str, body: Any = None, *, method: str | None = None
        ) -> Any:
            if path.endswith("/agents"):
                return AGENTS
            if method == "POST" and path.endswith("/issues"):
                posts["count"] += 1
                if posts["count"] == 2:
                    raise RuntimeError("second mission failed")
            return pc(path, body, method)

    monkeypatch.setattr(install, "PRIVATE", private)
    monkeypatch.setattr(team, "paperclip_owner", lambda *_a: FlakyApi())

    base = spec()["reporting"]
    declared = missions.parse(
        {
            "missions": {
                "reporting": base,
                "exports": {**base, "title": "Exports accuracy"},
            }
        }
    )["missions"]
    with pytest.raises(RuntimeError, match="second mission failed"):
        missions.apply_guest({"missions": declared})
    assert len(pc.issues) == 1
    assert (private / missions._DECLARED_MARKER).is_file()
    # A retry with missions removed now parks the queue created before
    # the failure, instead of returning early on the missing marker.
    missions.apply_guest({})
    assert next(iter(pc.issues.values()))["status"] == "backlog"


def test_create_parked_omits_monitor_and_activation_rearms() -> None:
    pc = FakePaperclip()
    queue = _create(
        pc, starts_at="2030-02-01T00:00:00Z", first_check_at="2030-02-02T00:00:00Z"
    )
    assert queue["status"] == "backlog"
    assert "monitor" not in queue["executionPolicy"]
    assert missions.reconcile(
        pc,
        "co-1",
        _declared(
            starts_at="2030-02-01T00:00:00Z",
            first_check_at="2030-02-02T00:00:00Z",
        ),
        AGENTS,
        now=datetime(2030, 2, 1, 12, tzinfo=UTC),
    ) == {"reporting": "updated"}
    assert queue["status"] == "in_progress"
    assert queue["executionPolicy"]["monitor"]["nextCheckAt"] == "2030-02-02T00:00:00Z"
    # A second apply does not re-arm or rewrite.
    assert missions.reconcile(
        pc,
        "co-1",
        _declared(
            starts_at="2030-02-01T00:00:00Z",
            first_check_at="2030-02-02T00:00:00Z",
        ),
        AGENTS,
        now=datetime(2030, 2, 1, 12, tzinfo=UTC),
    ) == {"reporting": "unchanged"}


def test_disable_then_enable_rearms_cleared_monitor() -> None:
    pc = FakePaperclip()
    declared = _declared()
    assert missions.reconcile(
        pc, "co-1", declared, AGENTS, now=datetime(2030, 1, 1, 12, tzinfo=UTC)
    ) == {"reporting": "created"}
    queue = next(r for r in pc.issues.values() if missions.slug_from(r) == "reporting")
    assert queue["status"] == "in_progress"
    assert missions.reconcile(
        pc,
        "co-1",
        _declared(enabled=False),
        AGENTS,
        now=datetime(2030, 1, 1, 13, tzinfo=UTC),
    ) == {"reporting": "updated"}
    assert queue["status"] == "backlog"
    # Parking cleared the monitor (as Paperclip does).
    assert "monitor" not in queue["executionPolicy"]
    assert missions.reconcile(
        pc, "co-1", declared, AGENTS, now=datetime(2030, 1, 1, 14, tzinfo=UTC)
    ) == {"reporting": "updated"}
    assert queue["status"] == "in_progress"
    assert queue["executionPolicy"]["monitor"]["nextCheckAt"] == "2030-01-02T00:00:00Z"


def test_activation_after_first_check_passed_arms_no_monitor() -> None:
    pc = FakePaperclip()
    queue = _create(
        pc, starts_at="2030-02-01T00:00:00Z", first_check_at="2030-02-02T00:00:00Z"
    )
    assert queue["status"] == "backlog"
    assert missions.reconcile(
        pc,
        "co-1",
        _declared(
            starts_at="2030-02-01T00:00:00Z",
            first_check_at="2030-02-02T00:00:00Z",
        ),
        AGENTS,
        now=datetime(2030, 2, 3, tzinfo=UTC),
    ) == {"reporting": "updated"}
    assert queue["status"] == "in_progress"
    assert "monitor" not in queue["executionPolicy"]


def test_user_assigned_queue_activates_without_monitor() -> None:
    # Hand the queue to a person, disable the mission and apply, then
    # re-enable before first_check_at: activation must not arm a monitor
    # on a user-assigned queue, or the apply aborts with a 422.
    pc = FakePaperclip()
    queue = _create(pc)
    queue["assigneeUserId"] = "user-9"
    assert missions.reconcile(
        pc,
        "co-1",
        _declared(enabled=False),
        AGENTS,
        now=datetime(2030, 1, 1, 13, tzinfo=UTC),
    ) == {"reporting": "updated"}
    assert queue["status"] == "backlog"
    assert "monitor" not in queue["executionPolicy"]
    assert missions.reconcile(
        pc, "co-1", _declared(), AGENTS, now=datetime(2030, 1, 1, 14, tzinfo=UTC)
    ) == {"reporting": "updated"}
    assert queue["status"] == "in_progress"
    assert queue["assigneeUserId"] == "user-9"
    assert "monitor" not in queue["executionPolicy"]
    # A later apply stays unchanged instead of failing on every run.
    assert missions.reconcile(
        pc, "co-1", _declared(), AGENTS, now=datetime(2030, 1, 1, 15, tzinfo=UTC)
    ) == {"reporting": "unchanged"}


def test_assignee_follows_config_when_parked() -> None:
    pc = FakePaperclip()
    queue = _create(pc)
    queue["status"] = "backlog"
    queue["assigneeAgentId"] = "ag-other"
    assert missions.reconcile(
        pc,
        "co-1",
        _declared(),
        AGENTS,
        now=datetime(2030, 1, 1, 12, tzinfo=UTC),
    ) == {"reporting": "updated"}
    assert queue["assigneeAgentId"] == "ag-lead"
    assert queue["status"] == "in_progress"
    assert queue["executionPolicy"]["monitor"]["nextCheckAt"] == "2030-01-02T00:00:00Z"


def test_slug_from_ignores_marker_quoted_below_first_line() -> None:
    body = missions.describe("reporting", _declared()["reporting"])
    assert missions.slug_from({"description": body}) == "reporting"
    # A child quoting the queue body carries the marker, but not first.
    assert missions.slug_from({"description": "Quoted:\n\n" + body}) is None
    assert missions.slug_from({"description": "\n" + body}) is None


@pytest.mark.parametrize("child_id", ["a-child", "zz-child"])
def test_child_quoting_queue_body_is_not_the_queue(child_id: str) -> None:
    # FakePaperclip lists by id, so a-child precedes the created queue
    # (iss-1) and zz-child follows it: the quoted child must be left
    # alone and the real queue must stay active in either order.
    pc = FakePaperclip()
    queue = _create(pc)
    declared = _declared()
    child = {
        "id": child_id,
        "title": "Fix export",
        "description": "Quoting the queue:\n\n"
        + missions.describe("reporting", declared["reporting"]),
        "status": "in_progress",
        "priority": "high",
        "assigneeAgentId": "ag-lead",
    }
    pc.issues[child_id] = child
    snapshot = dict(child)
    writes_before = [c for c in pc.calls if c[0] in {"POST", "PATCH"}]
    assert missions.reconcile(pc, "co-1", declared, AGENTS, now=NOW) == {
        "reporting": "unchanged"
    }
    assert pc.issues[child_id] == snapshot
    assert queue["status"] == "in_progress"
    assert [c for c in pc.calls if c[0] in {"POST", "PATCH"}] == writes_before


def test_offset_pagination_duplicate_is_deduplicated_without_parking() -> None:
    pc = FakePaperclip()
    queue = _create(pc)
    for idx in range(99):
        pc.issues[f"filler-{idx:03d}"] = {
            "id": f"filler-{idx:03d}",
            "title": f"Filler {idx}",
            "description": "unrelated",
            "status": "todo",
            "priority": "low",
        }
    real_call = pc.__call__

    def overlapping_pages(
        path: str, body: Any = None, method: str | None = None
    ) -> Any:
        if "limit=100&offset=0" in path:
            return [pc.issues[f"filler-{idx:03d}"] for idx in range(99)] + [dict(queue)]
        if "limit=100&offset=100" in path:
            return [dict(queue)]
        return real_call(path, body, method=method)

    writes_before = [c for c in pc.calls if c[0] in {"POST", "PATCH"}]
    assert missions.reconcile(
        overlapping_pages, "co-1", _declared(), AGENTS, now=NOW
    ) == {"reporting": "unchanged"}
    assert queue["status"] == "in_progress"
    assert [c for c in pc.calls if c[0] in {"POST", "PATCH"}] == writes_before


@pytest.mark.parametrize("dup_status", ["done", "cancelled", "backlog"])
def test_canonical_queue_prefers_active_open_over_terminal_or_backlog(
    dup_status: str,
) -> None:
    pc = FakePaperclip()
    queue = _create(pc)
    declared = _declared()
    dup_id = "000-dup-first"
    pc.issues[dup_id] = {
        "id": dup_id,
        "title": declared["reporting"]["title"],
        "description": missions.describe("reporting", declared["reporting"]),
        "status": dup_status,
        "priority": "medium",
        "createdAt": "2029-01-01T00:00:00Z",
    }
    assert missions.reconcile(pc, "co-1", declared, AGENTS, now=NOW) == {
        "reporting": "unchanged"
    }
    assert queue["status"] == "in_progress"
    assert pc.issues[dup_id]["status"] == dup_status


def test_canonical_queue_prefers_older_active_queue_over_newer_duplicate() -> None:
    pc = FakePaperclip()
    queue = _create(pc)
    queue["createdAt"] = "2030-01-01T00:00:00Z"
    declared = _declared()
    dup_id = "000-newer-dup"
    pc.issues[dup_id] = {
        "id": dup_id,
        "title": declared["reporting"]["title"],
        "description": missions.describe("reporting", declared["reporting"]),
        "status": "in_progress",
        "priority": "medium",
        "createdAt": "2030-02-01T00:00:00Z",
    }
    assert missions.reconcile(pc, "co-1", declared, AGENTS, now=NOW) == {
        "reporting": "unchanged"
    }
    assert queue["status"] == "in_progress"
    assert pc.issues[dup_id]["status"] == "backlog"


def test_detail_fetch_failure_aborts_reconcile_without_patching() -> None:
    pc = FakePaperclip()
    queue = _create(pc)
    queue["status"] = "backlog"
    real_call = pc.__call__

    def fail_detail(path: str, body: Any = None, method: str | None = None) -> Any:
        if path == f"/api/issues/{queue['id']}" and method is None:
            raise RuntimeError("transient 502")
        return real_call(path, body, method=method)

    writes_before = [c for c in pc.calls if c[0] in {"POST", "PATCH"}]
    with pytest.raises(RuntimeError, match="transient 502"):
        missions.reconcile(fail_detail, "co-1", _declared(), AGENTS, now=NOW)
    assert queue["status"] == "backlog"
    assert [c for c in pc.calls if c[0] in {"POST", "PATCH"}] == writes_before


@pytest.mark.parametrize(
    ("error_kind", "expected_calls", "expected_sleeps"),
    [("http", 1, []), ("timeout", 3, [2.0, 4.0])],
)
def test_apply_guest_stops_on_http_error_or_exhausted_read_retries(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    error_kind: str,
    expected_calls: int,
    expected_sleeps: list[float],
) -> None:
    import time
    from urllib.error import HTTPError

    from control_plane.sandbox import install, team

    private = tmp_path / "private"
    (private / "team").mkdir(parents=True)
    (private / "team" / team.POLICY).write_text(
        '{"companyId": "co-1", "projectId": "proj-1"}'
    )
    calls = 0
    sleeps: list[float] = []
    monkeypatch.setattr(time, "sleep", sleeps.append)
    monkeypatch.setattr(install, "PRIVATE", private)
    exc: Exception = (
        HTTPError("http://x", 500, "err", None, None)  # type: ignore[arg-type]
        if error_kind == "http"
        else TimeoutError("down")
    )

    class AlwaysFailApi:
        def call(
            self, _path: str, _body: Any = None, *, method: str | None = None
        ) -> Any:
            nonlocal calls
            calls += 1
            raise exc

    monkeypatch.setattr(team, "paperclip_owner", lambda *_a: AlwaysFailApi())
    with pytest.raises(type(exc)):
        missions.apply_guest({"missions": _declared()})
    assert calls == expected_calls
    assert sleeps == expected_sleeps
