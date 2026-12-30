"""Verify standing team missions parse and reconcile as standing queues."""

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from control_plane.sandbox import missions
from tests.missions_fake import AGENTS, NOW, FakePaperclip, spec


def test_parse_defaults_and_renders_decision_rules() -> None:
    parsed = missions.parse({"missions": spec()})
    entry = parsed["missions"]["reporting"]
    assert entry["assignee"] == "lead"
    assert entry["enabled"] is True
    assert entry["priority"] == "medium"
    body = missions.describe("reporting", entry)
    assert "<!-- campo:mission:reporting -->" in body
    assert "Business outcome: Exports match the source data" in body
    assert "operational evidence" in body
    assert "user feedback" in body
    assert "parentId" in body  # child issue under the queue, no ticket needed
    assert "reuse it" in body  # existing work wins over a duplicate
    assert "immaterial, decline it" in body
    assert "Do not poll" in body
    assert "utilization target" in body
    payload = missions.queue_payload("reporting", entry, "ag-lead", "proj-1")
    assert payload["status"] == "in_progress"
    assert (
        payload["executionPolicy"]["monitor"]["nextCheckAt"] == "2030-01-02T00:00:00Z"
    )
    assert "cron" not in str(payload)


@pytest.mark.parametrize(
    ("overrides", "match"),
    [
        ({"sources": []}, "non-empty"),
        ({"sources": ["rumour"]}, "drawn from"),
        ({"sources": ["user_feedback", "user_feedback"]}, "repeat"),
        ({"ends_at": "2030-01-01T00:00:00Z"}, "after"),
        ({"first_check_at": "2030-04-01T00:00:00Z"}, "inside the active window"),
        ({"starts_at": "2030-01-01T09:00:00+09:00"}, "UTC"),
        ({"cron": "*/30 * * * *"}, "Invalid missions.reporting mapping"),
    ],
)
def test_parse_rejects_bad_window_sources_and_polling(
    overrides: Any, match: str
) -> None:
    with pytest.raises(ValueError, match=match):
        missions.parse({"missions": spec(**overrides)})


def test_reconcile_is_idempotent_updates_and_parks_removed() -> None:
    pc = FakePaperclip()
    pc.issues["user-1"] = {
        "id": "user-1",
        "title": "Hand-created",
        "description": "No mission marker",
        "status": "in_progress",
    }
    declared = missions.parse({"missions": spec()})["missions"]
    assert missions.reconcile(
        pc,
        "co-1",
        declared,
        AGENTS,
        project_id="proj-1",
        now=datetime(2030, 1, 1, tzinfo=UTC),  # before first_check_at
    ) == {"reporting": "created"}
    created = next(r for r in pc.issues.values() if r["id"] != "user-1")
    assert created["projectId"] == "proj-1"
    assert created["assigneeAgentId"] == "ag-lead"

    writes_before = [c for c in pc.calls if c[0] in {"POST", "PATCH"}]
    assert missions.reconcile(
        pc, "co-1", declared, AGENTS, project_id="proj-1", now=NOW
    ) == {"reporting": "unchanged"}
    assert [c for c in pc.calls if c[0] in {"POST", "PATCH"}] == writes_before

    declared["reporting"]["title"] = "Reporting accuracy, refreshed"
    assert missions.reconcile(
        pc, "co-1", declared, AGENTS, project_id="proj-1", now=NOW
    ) == {"reporting": "updated"}
    assert created["title"] == "Reporting accuracy, refreshed"
    # Updates never rewrite executionPolicy, so the handled monitor stays handled.
    assert (
        created["executionPolicy"]["monitor"]["nextCheckAt"] == "2030-01-02T00:00:00Z"
    )

    assert missions.reconcile(pc, "co-1", {}, AGENTS, now=NOW) == {
        "reporting": "paused"
    }
    assert created["status"] == "backlog"
    assert pc.issues["user-1"]["status"] == "in_progress"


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


@pytest.mark.parametrize("status", ["done", "cancelled", "blocked", "in_review"])
def test_reapply_preserves_lead_or_human_status(status: str) -> None:
    pc = FakePaperclip()
    queue = _create(pc)
    assert queue["status"] == "in_progress"
    queue["status"] = status
    writes_before = [c for c in pc.calls if c[0] in {"POST", "PATCH"}]
    assert missions.reconcile(pc, "co-1", _declared(), AGENTS, now=NOW) == {
        "reporting": "unchanged"
    }
    assert queue["status"] == status
    assert [c for c in pc.calls if c[0] in {"POST", "PATCH"}] == writes_before


def test_enable_disable_and_window_transitions_only() -> None:
    pc = FakePaperclip()
    queue = _create(pc)
    # Disabling parks the queue; re-enabling activates it again.
    assert missions.reconcile(
        pc, "co-1", _declared(enabled=False), AGENTS, now=NOW
    ) == {"reporting": "updated"}
    assert queue["status"] == "backlog"
    assert missions.reconcile(pc, "co-1", _declared(), AGENTS, now=NOW) == {
        "reporting": "updated"
    }
    assert queue["status"] == "in_progress"
    # After ends_at, an active queue parks; before starts_at it is created parked.
    assert missions.reconcile(
        pc, "co-1", _declared(), AGENTS, now=datetime(2030, 4, 1, tzinfo=UTC)
    ) == {"reporting": "updated"}
    assert queue["status"] == "backlog"
    early = FakePaperclip()
    early_queue = _create(
        early, starts_at="2030-02-01T00:00:00Z", first_check_at="2030-02-02T00:00:00Z"
    )
    assert early_queue["status"] == "backlog"
    # ... and activates once the window opens.
    assert missions.reconcile(
        early,
        "co-1",
        _declared(
            starts_at="2030-02-01T00:00:00Z", first_check_at="2030-02-02T00:00:00Z"
        ),
        AGENTS,
        now=datetime(2030, 2, 2, tzinfo=UTC),
    ) == {"reporting": "updated"}
    assert early_queue["status"] == "in_progress"


def test_truncated_list_rows_do_not_duplicate_queue() -> None:
    pc = FakePaperclip(truncate=1200)
    declared = _declared()
    assert missions.reconcile(pc, "co-1", declared, AGENTS, now=NOW) == {
        "reporting": "created"
    }
    assert missions.reconcile(pc, "co-1", declared, AGENTS, now=NOW) == {
        "reporting": "unchanged"
    }
    assert len(pc.issues) == 1


def test_priority_reconciles_and_first_check_at_is_creation_only() -> None:
    pc = FakePaperclip()
    queue = _create(pc)
    assert missions.reconcile(
        pc, "co-1", _declared(priority="high"), AGENTS, now=NOW
    ) == {"reporting": "updated"}
    assert queue["priority"] == "high"
    # A changed first_check_at must not re-arm the handled monitor.
    assert missions.reconcile(
        pc,
        "co-1",
        _declared(priority="high", first_check_at="2030-01-20T00:00:00Z"),
        AGENTS,
        now=NOW,
    ) == {"reporting": "unchanged"}
    assert queue["executionPolicy"]["monitor"]["nextCheckAt"] == "2030-01-02T00:00:00Z"


def test_first_check_at_compared_as_datetimes_not_strings() -> None:
    # Same instant as starts_at, written with +00:00 instead of Z.
    parsed = missions.parse(
        {"missions": spec(first_check_at="2030-01-01T00:00:00+00:00")}
    )
    assert (
        parsed["missions"]["reporting"]["first_check_at"] == "2030-01-01T00:00:00+00:00"
    )


def test_removed_in_review_queue_parks() -> None:
    pc = FakePaperclip()
    queue = _create(pc)
    queue["status"] = "in_review"
    assert missions.reconcile(pc, "co-1", {}, AGENTS, now=NOW) == {
        "reporting": "paused"
    }
    assert queue["status"] == "backlog"


def test_completed_epic_and_export_discrepancy_queue_stays_active() -> None:
    # The issue scenario, as far as Campo controls it: the epic is done,
    # the discrepancy becomes a child under the queue, and re-applying
    # leaves both untouched with the queue still active.
    pc = FakePaperclip()
    epic = {
        "id": "epic-1",
        "title": "Reporting epic",
        "description": "Curated list",
        "status": "done",
    }
    pc.issues["epic-1"] = epic
    queue = _create(pc)
    pc.issues["child-1"] = {
        "id": "child-1",
        "title": "Export discrepancy: totals off by one row",
        "description": "Reproducible evidence",
        "status": "in_progress",
        "parentId": queue["id"],
    }
    assert missions.reconcile(pc, "co-1", _declared(), AGENTS, now=NOW) == {
        "reporting": "unchanged"
    }
    assert queue["status"] == "in_progress"
    assert epic["status"] == "done"
    assert pc.issues["child-1"]["parentId"] == queue["id"]


def test_apply_guest_reconciles_and_parks_removal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from control_plane.sandbox import install, team

    private = tmp_path / "private"
    directory = private / "team"
    directory.mkdir(parents=True)
    (directory / team.POLICY).write_text('{"companyId": "co-1", "projectId": "proj-1"}')
    pc = FakePaperclip()

    class FakeApi:
        def call(
            self, path: str, body: Any = None, *, method: str | None = None
        ) -> Any:
            if path.endswith("/agents"):
                return AGENTS
            return pc(path, body, method)

    monkeypatch.setattr(install, "PRIVATE", private)
    monkeypatch.setattr(team, "paperclip_owner", lambda *_a: FakeApi())
    missions.apply_guest({"missions": _declared()})
    assert len(pc.issues) == 1
    assert (private / missions._DECLARED_MARKER).is_file()
    # Removing the last mission (no missions block) parks the queue.
    missions.apply_guest({})
    assert next(iter(pc.issues.values()))["status"] == "backlog"
    assert not (private / missions._DECLARED_MARKER).exists()
    # No-op when nothing was ever declared.
    missions.apply_guest({})
    assert len(pc.issues) == 1


def test_guest_apply_sandbox_calls_missions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from control_plane.sandbox import delivery, guest, install, tool_delivery
    from control_plane.sandbox import missions as missions_module

    private = tmp_path / "private"
    private.mkdir()
    monkeypatch.setattr(install, "PRIVATE", private)
    seen: list[dict[str, Any]] = []
    monkeypatch.setattr(guest, "model_only", lambda _request: None)
    monkeypatch.setattr(guest, "inventory", lambda: {})
    monkeypatch.setattr(tool_delivery, "reconcile", lambda *_a: None)
    monkeypatch.setattr(delivery, "apply_guest", lambda *_a: None)
    monkeypatch.setattr(
        missions_module, "apply_guest", lambda request: seen.append(request)
    )
    request = {"ports": {"forgejo": 33689}, "board": False, "missions": {}}
    guest.apply_sandbox("model", request)
    assert seen == [request]


def test_first_check_at_offset_normalized_to_z_in_payload() -> None:
    parsed = missions.parse(
        {"missions": spec(first_check_at="2030-01-02T00:00:00+00:00")}
    )
    entry = parsed["missions"]["reporting"]
    payload = missions.queue_payload("reporting", entry, "ag-lead", "proj-1")
    assert (
        payload["executionPolicy"]["monitor"]["nextCheckAt"] == "2030-01-02T00:00:00Z"
    )


@pytest.mark.parametrize("status", ["in_review", "blocked", "todo"])
def test_disable_and_window_end_park_open_working_statuses(status: str) -> None:
    pc = FakePaperclip()
    queue = _create(pc)
    queue["status"] = status
    assert missions.reconcile(
        pc, "co-1", _declared(enabled=False), AGENTS, now=NOW
    ) == {"reporting": "updated"}
    assert queue["status"] == "backlog"
    # Passing ends_at parks the same way.
    pc2 = FakePaperclip()
    queue2 = _create(pc2)
    queue2["status"] = status
    assert missions.reconcile(
        pc2, "co-1", _declared(), AGENTS, now=datetime(2030, 4, 1, tzinfo=UTC)
    ) == {"reporting": "updated"}
    assert queue2["status"] == "backlog"


@pytest.mark.parametrize("status", ["done", "cancelled"])
def test_disable_preserves_terminal_statuses(status: str) -> None:
    pc = FakePaperclip()
    queue = _create(pc)
    queue["status"] = status
    assert missions.reconcile(
        pc, "co-1", _declared(enabled=False), AGENTS, now=NOW
    ) == {"reporting": "unchanged"}
    assert queue["status"] == status


def test_assignee_not_taken_from_review_user_or_active_queue() -> None:
    pc = FakePaperclip()
    queue = _create(pc)
    queue["assigneeAgentId"] = "ag-other"
    queue["status"] = "in_review"
    writes_before = [c for c in pc.calls if c[0] in {"POST", "PATCH"}]
    assert missions.reconcile(pc, "co-1", _declared(), AGENTS, now=NOW) == {
        "reporting": "unchanged"
    }
    assert queue["assigneeAgentId"] == "ag-other"
    assert [c for c in pc.calls if c[0] in {"POST", "PATCH"}] == writes_before

    queue["status"] = "in_progress"
    queue["assigneeUserId"] = "user-9"
    assert missions.reconcile(pc, "co-1", _declared(), AGENTS, now=NOW) == {
        "reporting": "unchanged"
    }
    assert queue["assigneeAgentId"] == "ag-other"
    assert queue["assigneeUserId"] == "user-9"

    del queue["assigneeUserId"]
    assert missions.reconcile(pc, "co-1", _declared(), AGENTS, now=NOW) == {
        "reporting": "unchanged"
    }
    assert queue["assigneeAgentId"] == "ag-other"


def test_manage_sends_missions_to_guest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json
    from unittest.mock import Mock

    from control_plane.sandbox import cli, settings

    lab = cli.Sandbox("limactl", tmp_path, "campo-test")
    sent: dict[str, Any] = {}
    monkeypatch.setattr(lab, "_supports", Mock(return_value=True))
    monkeypatch.setattr(
        lab,
        "guest",
        lambda *args, capture=False, data=None: sent.update(json.loads(data)),
    )
    config = settings.applied({"revision": "0" * 40, "missions": _declared()})
    config["ports"] = {"paperclip": 3100}
    lab.manage(config, "model")
    assert sent["missions"] == _declared()


def test_release_gate_requires_missions_support() -> None:
    from control_plane.sandbox import release

    with pytest.raises(RuntimeError, match="standing team missions"):
        release.check_optional_features(
            lambda _source, feature: feature != "missions",
            "/src",
            {"missions": _declared()},
            {},
            {},
        )
    release.check_optional_features(
        lambda _source, _feature: True, "/src", {"missions": _declared()}, {}, {}
    )


def test_apply_guest_retries_transient_read_timeouts_without_retrying_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import time

    from control_plane.sandbox import install, team

    private = tmp_path / "private"
    directory = private / "team"
    directory.mkdir(parents=True)
    (directory / team.POLICY).write_text('{"companyId": "co-1", "projectId": "proj-1"}')
    pc = FakePaperclip()
    seen_gets: dict[str, int] = {}
    sleeps: list[float] = []
    monkeypatch.setattr(time, "sleep", sleeps.append)

    class FlakyReadApi:
        def call(
            self, path: str, body: Any = None, *, method: str | None = None
        ) -> Any:
            if body is None and (method is None or method.upper() == "GET"):
                count = seen_gets.get(path, 0) + 1
                seen_gets[path] = count
                if count == 1 and (
                    path.endswith("/agents") or "/issues?limit=100&offset=0" in path
                ):
                    raise TimeoutError("timed out")
                if path.endswith("/agents"):
                    return AGENTS
            return pc(path, body, method)

    monkeypatch.setattr(install, "PRIVATE", private)
    monkeypatch.setattr(team, "paperclip_owner", lambda *_a: FlakyReadApi())
    missions.apply_guest({"missions": _declared()})
    assert len(pc.issues) == 1
    assert sleeps == [2.0, 2.0]

    post_calls = 0

    class FailingPostApi:
        def call(
            self, path: str, body: Any = None, *, method: str | None = None
        ) -> Any:
            nonlocal post_calls
            if path.endswith("/agents"):
                return AGENTS
            if body is not None:
                post_calls += 1
                raise TimeoutError("write timed out")
            return []

    sleeps.clear()
    monkeypatch.setattr(team, "paperclip_owner", lambda *_a: FailingPostApi())
    with pytest.raises(TimeoutError, match="write timed out"):
        missions.apply_guest({"missions": _declared()})
    assert post_calls == 1
    assert sleeps == []


def test_sandbox_api_uses_30s_default_timeout_and_honors_override() -> None:
    from contextlib import nullcontext

    from control_plane.sandbox import services

    seen_timeouts: list[float] = []

    class StubResponse:
        def read(self) -> bytes:
            return b'{"ok": true}'

    class StubOpener:
        def open(self, _request: Any, *, timeout: float) -> Any:
            seen_timeouts.append(timeout)
            return nullcontext(StubResponse())

    api = services.Api("http://127.0.0.1:3100")
    api.opener = StubOpener()  # type: ignore[assignment]
    assert api.call("/api/health") == {"ok": True}
    custom_api = services.Api("http://127.0.0.1:3100", timeout=60)
    custom_api.opener = StubOpener()  # type: ignore[assignment]
    assert custom_api.call("/api/health") == {"ok": True}
    assert seen_timeouts == [30, 60]
