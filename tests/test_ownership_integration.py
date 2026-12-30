"""Integration tests for ownership wiring across routing, delivery, and settings."""

import json
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from control_plane.delivery import board, recognition, reconcile
from control_plane.delivery import ownership as delivery_ownership
from control_plane.delivery.reconcile import Target, wake
from control_plane.routing import config as routing_config
from control_plane.routing import ownership as routing_ownership
from control_plane.routing import router
from control_plane.sandbox import settings
from tests.test_delivery import AGENT, LEAD, OTHER, Paperclip, mk, pull
from tests.test_ownership import POLICY
from tests.test_routing_router import LEAD as R_LEAD
from tests.test_routing_router import (
    NOW,
    ROUTING,
    TEAM,
    Desk,
    go,
    limit_run,
    ticket,
)


def _hide_related_work_in_lists(api: Any) -> Any:
    """Wrap a Paperclip double with the list/GET shape used by the live API."""

    def call(path: str, body: Any = None, method: Any = None) -> Any:
        result = api(path, body, method)
        if (
            body is None
            and method is None
            and path.startswith("/api/companies/")
            and "/issues" in path
        ):
            return [
                {key: value for key, value in row.items() if key != "relatedWork"}
                for row in result
            ]
        return result

    return call


def test_delivery_gate_prevents_tracker_creation_for_another_team() -> None:
    writes: list[tuple[str, object, object]] = []

    def api(path: str, body: object = None, method: object = None) -> list[object]:
        if body is not None or method is not None:
            writes.append((path, body, method))
        return []

    target = Target("other/research", "co", "proj", "engineer", ownership=POLICY)
    action = wake(
        api,
        target,
        {
            "number": 1,
            "title": "Synthetic",
            "body": "Research program: research-program-1",
        },
        "a" * 40,
    )
    assert action.startswith("ownership:")
    assert writes == []


def test_delivery_unreadable_tracker_fails_uncertain() -> None:
    writes: list[tuple[str, object, object]] = []

    def api(path: str, body: object = None, method: object = None) -> list[object]:
        if body is not None or method is not None:
            writes.append((path, body, method))
        raise RuntimeError("tracker unavailable")

    target = Target("campo-team/campo", "co", "proj", "qa", ownership=POLICY)
    action = delivery_ownership.pull_action(
        api, target, {"number": 1}, board.find_tracker
    )
    assert action is not None
    assert action.startswith("ownership:uncertain:")
    assert "ownership_evidence_unavailable" in action
    assert writes == []


def test_delivery_tracker_empty_labels_do_not_hide_pull_labels() -> None:
    desk = Paperclip()
    desk.issues["tracker"] = {
        "id": "tracker",
        "projectId": "owned-project",
        "description": (
            f"{recognition.TRACKER_PREFIX}1 of `campo-team/campo`. One task per head."
        ),
        "status": "todo",
        "repository": "campo-team/campo",
        "title": "Delivery PR #1: old title",
        "labels": [],
    }
    target = replace(mk(ownership=POLICY), project_id="owned-project")
    action = delivery_ownership.pull_action(
        desk,
        target,
        pull(1, title="Renamed", labels=["team:research"]),
        board.find_tracker,
    )
    assert action is not None
    assert action.startswith("ownership:uncertain:")
    assert "conflicting_ownership" in action
    assert not any(method == "PATCH" for method, _, _ in desk.sent)


def test_delivery_reads_full_tracker_for_linked_work() -> None:
    desk = Paperclip()
    desk.issues["tracker"] = {
        "id": "tracker",
        "projectId": "owned-project",
        "description": (
            f"{recognition.TRACKER_PREFIX}1 of `campo-team/campo`. One task per head."
        ),
        "status": "todo",
        "repository": "campo-team/campo",
        "relatedWork": [{"issueId": "research-1"}],
    }
    desk.issues["research"] = {
        "id": "research-1",
        "projectId": "research-project",
        "status": "in_progress",
        "team": "research",
    }
    target = replace(mk(ownership=POLICY), project_id="owned-project")
    action = delivery_ownership.pull_action(
        _hide_related_work_in_lists(desk), target, pull(1), board.find_tracker
    )
    assert action is not None
    assert action.startswith("ownership:")
    assert not any(method == "PATCH" for method, _, _ in desk.sent)


def test_backfill_skips_other_team_and_allows_owned_issue() -> None:
    desk = Paperclip()
    desk.issues["issue"] = {
        "id": "i9",
        "projectId": "research-project",
        "repository": "example/research",
        "title": "research work",
        "status": "todo",
        "assigneeAgentId": OTHER,
    }
    assert board.backfill(desk, mk(ownership=POLICY), AGENT, LEAD) == []
    assert "executionPolicy" not in desk.one("issue")

    desk.issues["issue"] = {
        "id": "i9",
        "projectId": "owned-project",
        "repository": "campo-team/campo",
        "title": "owned work",
        "status": "todo",
        "assigneeAgentId": OTHER,
    }
    target = replace(
        mk(ownership=POLICY), reviewer_pool="qa", project_id="owned-project"
    )
    assert board.backfill(desk, target, AGENT, LEAD) == ["i9"]
    assert "executionPolicy" in desk.one("issue")


def test_backfill_reads_full_issue_for_linked_work() -> None:
    desk = Paperclip()
    desk.issues["issue"] = {
        "id": "i9",
        "projectId": "owned-project",
        "repository": "campo-team/campo",
        "title": "owned work",
        "status": "todo",
        "assigneeAgentId": OTHER,
        "relatedWork": [{"issueId": "research-1"}],
    }
    desk.issues["research"] = {
        "id": "research-1",
        "projectId": "research-project",
        "status": "in_progress",
        "team": "research",
    }
    target = replace(
        mk(ownership=POLICY), reviewer_pool="engineer", project_id="owned-project"
    )
    assert board.backfill(_hide_related_work_in_lists(desk), target, AGENT, LEAD) == []
    assert "executionPolicy" not in desk.one("issue")


def test_export_preserves_the_ownership_block() -> None:
    exported = settings._export_routing(
        {
            "enabled": True,
            "pools": {},
            "cooldown": {},
            "escalate_after_hours": 4,
            "ownership": POLICY,
        }
    )
    assert exported["ownership"] == POLICY


def test_routing_pool_role_and_invalid_id() -> None:
    routing = {**ROUTING, "ownership": POLICY}
    assert (
        routing_ownership.action(
            lambda path: [],
            routing,
            {"projectId": "owned-project"},
            "reviewer",
            refresh=False,
        )
        is None
    )
    calls: list[str] = []

    def record(path: str) -> dict[str, Any]:
        calls.append(path)
        return {}

    bad = routing_ownership.action(
        record,
        routing,
        {"id": "../companies", "projectId": "owned-project"},
        "reviewer",
    )
    assert calls == []
    assert bad == "ownership:uncertain:ownership_evidence_unavailable"


def test_routing_reads_full_issue_before_a_waiting_write() -> None:
    desk = Desk(
        [TEAM[0]],
        [
            ticket(
                projectId="owned-project",
                relatedWork=[{"issueId": "research-1"}],
            )
        ],
        [limit_run("id-tarik")],
    )
    desk.issues["research-1"] = {
        "id": "research-1",
        "status": "in_progress",
        "team": "research",
    }
    result = router.run(
        _hide_related_work_in_lists(desk),
        router.Place("co", R_LEAD),
        {**ROUTING, "ownership": POLICY},
        NOW,
    )
    assert result["routing:CAM-1"].startswith("ownership:")
    assert desk.writes == []
    assert desk.comments == {}


def test_routing_rechecks_claim_during_discovery() -> None:
    desk = Desk(TEAM, [ticket(projectId="owned-project")])
    real = desk.__call__
    reads = 0

    def racing(path: str, body: Any = None, method: Any = None) -> Any:
        nonlocal reads
        if method is None and path == "/api/issues/issue-CAM-1":
            reads += 1
            # Mutate only on the second GET (post-selection re-check) and leave
            # assigneeAgentId unchanged so ownership itself blocks the write.
            if reads == 2:
                desk.issues["issue-CAM-1"]["team"] = "research"
        return real(path, body, method)

    result = go(racing, routing={**ROUTING, "ownership": POLICY})
    assert reads == 2
    assert result["routing:CAM-1"].startswith("ownership:")
    assert desk.writes == []
    assert desk.comments == {}


@pytest.mark.parametrize("bad_id", ["../companies", " i9 ", "i9?x=1", "i9\\x"])
def test_backfill_rejects_invalid_and_padded_ids_without_api_call(
    bad_id: str,
) -> None:
    calls: list[tuple[str, object, object]] = []

    def api(path: str, body: object = None, method: object = None) -> dict[str, Any]:
        calls.append((path, body, method))
        return {"id": bad_id}

    result = delivery_ownership.read_for_backfill(
        api,
        mk(ownership=POLICY),
        {"id": bad_id},
        f"/api/issues/{bad_id}",
    )
    assert result is None
    assert calls == []

    desk = Paperclip()
    desk.issues["bad"] = {
        "id": bad_id,
        "projectId": "owned-project",
        "title": "bad id",
        "status": "todo",
        "assigneeAgentId": OTHER,
    }
    assert board.backfill(desk, mk(ownership=POLICY), AGENT, LEAD) == []
    assert not any(method == "PATCH" for method, _, _ in desk.sent)


@pytest.mark.parametrize("bad_ownership", [{}, {"teams": {}}])
def test_reconcile_main_rejects_empty_or_invalid_ownership(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    bad_ownership: dict[str, Any],
) -> None:
    routing_file = tmp_path / "routing.json"
    routing_file.write_text(json.dumps({**ROUTING, "ownership": bad_ownership}))
    monkeypatch.setattr(reconcile, "paperclip_from_env", lambda: lambda *a, **k: [])
    monkeypatch.setattr(
        reconcile,
        "provider_from_cli",
        lambda *a, **k: object(),
    )
    from control_plane.delivery import hold

    monkeypatch.setattr(hold, "exit_if_held", lambda _api: None)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "reconcile",
            "--git-provider",
            "forgejo",
            "--git-url",
            "https://git.example",
            "--git-token-file",
            str(tmp_path / "token"),
            "--repo",
            "campo-team/campo",
            "--company",
            "co",
            "--project",
            "proj",
            "--reviewer-pool",
            "engineer",
            "--routing",
            str(routing_file),
        ],
    )
    with pytest.raises(SystemExit) as exc:
        reconcile.main()
    assert exc.value.code == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["delivery"].startswith("failed:")


def test_route_pull_rejects_empty_ownership_policy() -> None:
    from datetime import UTC, datetime

    from control_plane.delivery import merge, states

    target = replace(mk(ownership={}), project_id="owned-project")
    item = merge.Facts(pull(1), [], [], [])
    verdict = states.Verdict(states.DRAFT, "draft")
    with pytest.raises(ValueError, match="ownership"):
        reconcile.route_pull(
            lambda *a, **k: [],
            target,
            verdict,
            datetime(2026, 12, 30, 12, 0, tzinfo=UTC),
            item,
        )


def test_routing_config_parse_valid_invalid_and_disabled(tmp_path: Path) -> None:
    parsed = routing_config.parse(
        {"enabled": False, "pools": {}, "ownership": POLICY},
        {},
        set(),
        tmp_path,
    )
    assert parsed is not None
    assert parsed["enabled"] is False
    from control_plane import ownership as ownership_policy

    assert parsed["ownership"] == ownership_policy.parse(POLICY)

    for bad in [{}, {"teams": {}}, {"teams": {"engineer": {}}, "unknown": True}]:
        with pytest.raises(ValueError, match="ownership"):
            routing_config.parse(
                {"enabled": False, "pools": {}, "ownership": bad},
                {},
                set(),
                tmp_path,
            )


@pytest.mark.parametrize(
    "issue",
    [
        {"projectId": "owned-project"},
        {"id": None, "projectId": "owned-project"},
        {"id": "", "projectId": "owned-project"},
        {"id": "   ", "projectId": "owned-project"},
    ],
)
def test_routing_refresh_rejects_missing_or_blank_ids(issue: dict[str, Any]) -> None:
    calls: list[str] = []

    def record(path: str) -> dict[str, Any]:
        calls.append(path)
        return {}

    result = routing_ownership.action(
        record, {**ROUTING, "ownership": POLICY}, issue, "reviewer"
    )
    assert calls == []
    assert result == "ownership:uncertain:ownership_evidence_unavailable"
