"""Unit tests for fail-closed Paperclip reads and DELETE failure handling."""

import pytest

from control_plane.clients.http import ClientError
from control_plane.delivery import board, merge, reconcile
from tests.test_autonomous_merge import CONF, GREEN, HEAD, NOW, SAFE, Forge, approval
from tests.test_autonomous_merge import pull as merge_pull
from tests.test_delivery import AGENT, OTHER, Paperclip, pull, review, run
from tests.test_delivery import HEAD as DEL_HEAD


@pytest.mark.parametrize(
    "payload",
    [
        None,
        {"error": "timeout"},
        [None],
        [{"status": "paused"}],
        [
            {"id": "aaaaaaaa-1111-4222-8333-444444444444", "status": "idle"},
            {"status": "paused"},
        ],
    ],
)
def test_inactive_logins_returns_none_on_malformed_payloads(payload):
    """CAM-601: never treat malformed /agents envelopes or rows as all-active."""

    def api(path, body=None, method=None):
        if path.endswith("/agents"):
            return payload
        return []

    assert board.inactive_logins(api, "co") is None


@pytest.mark.parametrize(
    "payload",
    [
        None,
        {"error": "timeout"},
        [None],
        [{"status": "running", "issueId": "i1"}, None],
    ],
)
def test_busy_issues_returns_none_on_malformed_payloads(payload):
    """CAM-587: never treat malformed /live-runs envelopes or rows as idle."""

    def api(path, body=None, method=None):
        if path.endswith("/live-runs"):
            return payload
        return []

    assert board.busy_issues(api, "co") is None


def test_busy_issues_extracts_all_issue_id_fields_and_ignores_queued():
    """CAM-587: only `running` runs across the three Paperclip ID fields block."""

    def api(path, body=None, method=None):
        del body, method
        if path.endswith("/live-runs"):
            return [
                {"status": "running", "issueId": "direct"},
                {"status": "running", "nativeIssueId": "native"},
                {"status": "running", "contextSnapshot": {"issueId": "ctx"}},
                {"status": "queued", "issueId": "waiting"},
            ]
        return []

    assert board.busy_issues(api, "co") == frozenset({"direct", "native", "ctx"})


def test_mixed_malformed_agents_holds_merge_until_recovery():
    """CAM-601: mixed valid/malformed /agents list holds with zero DELETE/POST."""
    from tests.test_autonomous_merge import Board

    paused_a = "pc-aaaaaaaa111142228333444444444444"
    pr = merge_pull(requested_reviewers=[{"login": paused_a}])
    forge = Forge([pr], [approval("reviewer-a")], GREEN, SAFE)
    forge.main_statuses = GREEN
    desk = Board()

    state = {
        "agents": [
            {"id": paused_a[3:], "status": "idle"},
            {"status": "paused"},
        ]
    }

    def api(path, body=None, method=None):
        if path.endswith("/agents"):
            return state["agents"]
        return desk(path, body, method)

    held = merge.run(forge, api, CONF, NOW)
    assert held == {f"PR-7@{HEAD}": "held: cannot verify reviewer status in Paperclip"}
    assert not forge.deleted
    assert not forge.merged

    state["agents"] = [{"id": paused_a[3:], "status": "paused"}]
    merged = merge.run(forge, api, CONF, NOW)
    assert merged == {f"PR-7@{HEAD}": f"merged at {HEAD}"}
    assert forge.deleted
    assert forge.merged


def test_mixed_malformed_live_runs_defers_reconcile_until_recovery():
    """CAM-587: mixed valid/malformed /live-runs defers PATCH until clean read."""
    author_login = f"pc-{OTHER.replace('-', '')}"
    desk = Paperclip()
    pr = pull(user={"login": author_login})
    assert run(desk, [pr], []) == {f"PR-6@{DEL_HEAD}": "open"}
    tracker = desk.one("PR-6")
    tracker["assigneeAgentId"] = AGENT

    state: dict[str, object] = {"runs": [{"status": "idle", "issueId": "other"}, None]}

    def flaky(path, body=None, method=None):
        if path.split("?")[0].endswith("/live-runs"):
            return state["runs"]
        return desk(path, body, method)

    verdict_rows = [review("REQUEST_CHANGES", id=7, user={"login": "reviewer"})]
    assert run(flaky, [pr], verdict_rows) == {f"PR-6@{DEL_HEAD}": reconcile.DEFERRED}
    assert tracker["assigneeAgentId"] == AGENT

    state["runs"] = []
    assert run(flaky, [pr], verdict_rows) == {f"PR-6@{DEL_HEAD}": "changes-requested"}
    assert tracker["assigneeAgentId"] == OTHER


@pytest.mark.parametrize(
    ("merge_status", "expected"),
    [
        (200, f"merged at {HEAD}"),
        (405, "refused: HTTP 405"),
    ],
)
def test_land_swallows_delete_error_and_relies_on_forgejo_merge_gate(
    merge_status, expected
):
    """CAM-601: DELETE failure falls through safely to Forgejo's merge gate."""
    paused_b = "pc-bbbbbbbb111142228333444444444444"
    pr = merge_pull(requested_reviewers=[{"login": paused_b}])

    class FailingDeleteForge(Forge):
        def request(self, method, path, body=None):
            if method == "DELETE":
                raise ClientError("DELETE", path, 403)
            return super().request(method, path, body)

    forge = FailingDeleteForge(
        [pr], [approval("reviewer-a")], GREEN, SAFE, merge_status=merge_status
    )
    forge.main_statuses = GREEN
    head, result = merge.land(forge, CONF, pr, inactive_reviewers=frozenset({paused_b}))
    assert head == HEAD
    assert result == expected
    assert len(forge.merged) == 1
