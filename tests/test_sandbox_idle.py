"""Sandbox idle checks ignore only runs orphaned by terminal issues."""

from unittest.mock import Mock

import pytest

from control_plane.sandbox import drain_guest, health, managed_models
from control_plane.sandbox.services import ApiError


def api_for(runs, issues):
    api = Mock()

    def call(path, body=None, **kwargs):
        del body, kwargs
        if path == "/api/instance/task-drain":
            return {"draining": False}
        if path == "/api/companies":
            return [{"id": "company-1"}]
        if path.endswith("/live-runs"):
            return runs
        if path.startswith("/api/issues/"):
            issue_id = path.rsplit("/", 1)[-1]
            issue = issues.get(issue_id)
            if isinstance(issue, Exception):
                raise issue
            return issue
        raise AssertionError(path)

    api.call.side_effect = call
    return api


@pytest.mark.parametrize("issue_status", ["cancelled", "done"])
def test_require_idle_ignores_queued_runs_on_terminal_issues(issue_status):
    run = {
        "id": "run-1",
        "status": "queued",
        "issueId": "issue-1",
        "createdAt": "2026-12-20T15:32:42Z",
    }
    api = api_for([run], {"issue-1": {"status": issue_status}})

    managed_models.require_idle(api, "team")

    assert api.call.call_count == 3


def test_require_idle_finds_issue_through_run_context():
    run = {
        "id": "run-1",
        "status": "queued",
        "contextSnapshot": {"issueId": "issue-1"},
    }
    api = api_for([run], {"issue-1": {"status": "cancelled"}})

    managed_models.require_idle(api, "team")


def test_require_idle_still_blocks_queued_run_on_active_issue():
    run = {"id": "run-1", "status": "queued", "issueId": "issue-1"}
    api = api_for([run], {"issue-1": {"status": "in_progress"}})

    with pytest.raises(RuntimeError, match="active Paperclip runs"):
        managed_models.require_idle(api, "team")


def test_require_idle_still_blocks_running_run_on_terminal_issue():
    run = {"id": "run-1", "status": "running", "issueId": "issue-1"}
    api = api_for([run], {"issue-1": {"status": "cancelled"}})

    with pytest.raises(RuntimeError, match="active Paperclip runs"):
        managed_models.require_idle(api, "team")

    assert api.call.call_count == 1


def test_require_idle_does_not_hide_active_run_behind_stale_run():
    stale = {"id": "stale", "status": "queued", "issueId": "issue-1"}
    active = {"id": "active", "status": "queued", "issueId": "issue-2"}
    api = api_for(
        [stale, active],
        {"issue-1": {"status": "cancelled"}, "issue-2": {"status": "ready"}},
    )

    with pytest.raises(RuntimeError, match="active Paperclip runs"):
        managed_models.require_idle(api, "team")


def test_require_idle_fails_closed_when_issue_status_is_unknown():
    run = {"id": "run-1", "status": "queued", "issueId": "issue-1"}
    api = api_for([run], {})

    with pytest.raises(RuntimeError, match="active Paperclip runs"):
        managed_models.require_idle(api, "team")


def test_guest_idle_check_uses_the_same_stale_run_filter(tmp_path, monkeypatch):
    run = {"id": "run-1", "status": "queued", "issueId": "issue-1"}
    api = api_for([run], {"issue-1": {"status": "done"}})
    monkeypatch.setattr(health, "Api", lambda _origin: api)
    monkeypatch.setattr(health, "sign_in_paperclip", lambda *_args: None)
    password = tmp_path / "password"
    password.write_text("fixture-password\n")

    health.require_idle(12345, "owner@example.test", password)


def test_require_idle_names_run_and_issue_when_issue_lookup_fails():
    run = {"id": "run-1", "status": "queued", "issueId": "issue-1"}
    api = api_for([run], {"issue-1": ApiError("/api/issues/issue-1", 404)})

    with pytest.raises(RuntimeError) as exc_info:
        managed_models.require_idle(api, "team")

    message = str(exc_info.value)
    assert "run-1" in message
    assert "issue-1" in message
    assert "HTTP 404" in message


@pytest.mark.parametrize("issue_status", ["cancelled", "done", "in_progress"])
def test_guest_and_host_idle_filters_agree(issue_status):
    run = {"id": "run-1", "status": "queued", "issueId": "issue-1"}
    issues = {"issue-1": {"status": issue_status}}

    host_active = managed_models.active_runs(api_for([run], issues), "team")
    guest_active = drain_guest.has_live_runs(api_for([run], issues))

    assert bool(host_active) is guest_active


def test_guest_drain_names_run_and_issue_when_issue_lookup_fails():
    run = {"id": "run-1", "status": "queued", "issueId": "issue-1"}
    api = api_for(
        [run],
        {"issue-1": drain_guest.DrainError("/api/issues/issue-1 returned HTTP 404")},
    )

    with pytest.raises(drain_guest.DrainError) as exc_info:
        drain_guest.has_live_runs(api)

    message = str(exc_info.value)
    assert "run-1" in message
    assert "issue-1" in message
    assert "HTTP 404" in message
