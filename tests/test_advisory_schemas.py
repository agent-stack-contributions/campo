"""Cross-module schema contract tests from collect_bundles through advisory consumers."""

from datetime import UTC, datetime, timedelta

import pytest

from control_plane.advisory import deliveries, scorecard, telemetry, trace
from control_plane.advisory.collect import Readers, collect_bundles

NOW = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
AGENT_ID = "00000000-0000-4000-8000-000000000011"
LOGIN = "pc-" + AGENT_ID.replace("-", "")


def _ago(days: int) -> str:
    return (NOW - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _collected_bundles() -> list[dict[str, object]]:
    issues = [
        {
            "id": "i-1",
            "identifier": "SYN-1",
            "title": "Merged delivery",
            "status": "done",
            "startedAt": _ago(30),
            "completedAt": _ago(20),
        },
        {
            "id": "i-2",
            "identifier": "SYN-2",
            "title": "Superseded PR on done issue",
            "status": "done",
            "startedAt": _ago(28),
            "completedAt": _ago(18),
        },
        {
            "id": "i-3",
            "identifier": "SYN-3",
            "title": "Active runs-only task",
            "status": "in_progress",
            "startedAt": _ago(2),
            "completedAt": None,
        },
    ]
    agents = [
        {
            "id": AGENT_ID,
            "metadata": {
                "campoIdentity": "linus-dev",
                "campoRole": "engineer",
                "campoModel": "gpt-5.4",
            },
        }
    ]
    runs = [
        {
            "id": "r-1",
            "agentId": AGENT_ID,
            "issueId": "i-1",
            "billingMode": "api",
            "costUsd": "1.25",
            "createdAt": _ago(21),
            "usageJson": {"model": "gpt-5.4", "provider": "openai"},
        },
        {
            "id": "r-2",
            "agentId": AGENT_ID,
            "issueId": "i-2",
            "billingMode": "api",
            "costUsd": "0.75",
            "createdAt": _ago(19),
            "usageJson": {"model": "gpt-5.4", "provider": "openai"},
        },
        {
            "id": "r-3",
            "agentId": AGENT_ID,
            "issueId": "i-3",
            "billingMode": "local_metered",
            "costUsd": "0.10",
            "createdAt": _ago(1),
            "usageJson": {"model": "gpt-5.4", "provider": "local"},
        },
    ]
    comments = {
        "i-1": [{"body": "Opened PR #10", "created_at": _ago(21)}],
        "i-2": [{"body": "Opened PR #11", "created_at": _ago(19)}],
    }
    pulls = {
        10: {
            "number": 10,
            "user": {"login": LOGIN},
            "created_at": _ago(29),
            "merged": True,
            "merged_at": _ago(20),
            "closed_at": None,
            "state": "closed",
            "head": {"sha": "head-10"},
            "merge_base": "base-10",
            "labels": [{"name": "pool:engineer"}],
        },
        11: {
            "number": 11,
            "user": {"login": LOGIN},
            "created_at": _ago(27),
            "merged": False,
            "merged_at": None,
            "closed_at": _ago(18),
            "state": "closed",
            "head": {"sha": "head-11"},
            "merge_base": "base-11",
            "labels": [],
        },
    }
    reviews = {
        10: [{"state": "APPROVED", "user": {"login": "rev"}, "submitted_at": _ago(21)}],
        11: [],
    }
    ok_status = {
        "statuses": [
            {"context": "campo/check", "status": "success", "created_at": _ago(21)}
        ]
    }
    readers = Readers(
        list_issues=lambda page, _limit: issues if page == 1 else [],
        list_agents=lambda page, _limit: agents if page == 1 else [],
        list_runs=lambda page, _limit: runs if page == 1 else [],
        list_comments=lambda issue_id, page, _limit: (
            comments.get(issue_id, []) if page == 1 else []
        ),
        get_pull=lambda number: pulls[number],
        list_reviews=lambda number, page, _limit: (
            reviews[number] if page == 1 else []
        ),
        get_status=lambda _sha: ok_status,
    )
    return collect_bundles(readers)


def test_collected_bundles_flow_across_deliveries_trace_telemetry_and_scorecard() -> (
    None
):
    bundles = _collected_bundles()

    merged_delivery = deliveries.delivery(bundles[0], NOW)
    assert merged_delivery is not None
    assert merged_delivery["outcome"] == "merged"
    assert merged_delivery["clean"] is True
    assert merged_delivery["telemetry"]["attention_minutes"] is None

    # Closed unmerged PR whose collected issue object has status == "done".
    superseded_delivery = deliveries.delivery(bundles[1], NOW)
    assert superseded_delivery is not None
    assert superseded_delivery["outcome"] == "landed_elsewhere"
    assert superseded_delivery["clean"] is None
    assert superseded_delivery["telemetry"]["attention_minutes"] is None

    traced = trace.build_trace(bundles[0])
    assert traced["elapsed_seconds"] == 864000
    assert traced["agents"][0]["agent_name"] == "linus-dev"

    telemetry_report = telemetry.aggregate(bundles, as_of=NOW)
    scorecard_report = scorecard.aggregate(bundles, as_of=NOW)
    assert "by_identity" in telemetry_report
    assert "by_identity" in scorecard_report
    assert "by_agent" not in scorecard_report
    assert [r["name"] for r in telemetry_report["by_identity"]] == ["linus-dev"]
    assert [r["name"] for r in scorecard_report["by_identity"]] == ["linus-dev"]
    assert [r["name"] for r in scorecard_report["by_model"]] == ["gpt-5.4"]

    table = scorecard.render_table(scorecard_report)
    assert "identity" in table
    assert "model" in table
    assert "linus-dev" in table


def test_trace_agent_names_override_and_agents_validation() -> None:
    bundle = _collected_bundles()[0]
    bundle["agent_names"] = {AGENT_ID: "Explicit Name"}
    assert trace.build_trace(bundle)["agents"][0]["agent_name"] == "Explicit Name"

    bad_shapes: list[object] = [[], {"a": "not-an-object"}]
    for bad_agents in bad_shapes:
        with pytest.raises(ValueError, match="agents must map ids to objects"):
            trace.build_trace({"issue": {}, "agents": bad_agents})
