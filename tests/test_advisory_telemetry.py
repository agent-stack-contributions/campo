"""Delivery telemetry keeps run denominators, money and evidence separate."""

import json
import subprocess
import sys
from datetime import datetime
from pathlib import Path

import pytest

from control_plane.advisory.telemetry import aggregate

AS_OF = datetime.fromisoformat("2026-01-21T00:00:00Z")
COMPLETE = "2026-01-07T00:00:00Z"
REPO = Path(__file__).resolve().parents[1]


def bundle(name, runs, **evidence):
    return {
        "issue": {"identifier": name, "status": "done", "completedAt": COMPLETE},
        "agents": {"a": {"campoIdentity": "one"}, "b": {"campoIdentity": "two"}},
        "runs": runs,
        **evidence,
    }


def run(agent="a", model="model-a", **fields):
    return {"agentId": agent, "usageJson": {"model": model}, **fields}


def test_runs_are_independent_from_task_attribution():
    mixed = bundle("mixed", [run(status="failed"), run("b", status="timed_out")])
    multi_model = bundle(
        "multi", [run(status="queued"), run(model="model-b", status="cancelled")]
    )
    open_task = bundle("open", [run(status="succeeded"), run("missing", None)])
    open_task["issue"] = {"identifier": "open", "status": "in_progress"}
    report = aggregate(
        [mixed, multi_model, open_task, bundle("empty", [])], as_of=AS_OF
    )
    total = report["total"]
    assert (total["tasks_total"], total["completed_tasks"], total["runs_total"]) == (
        4,
        3,
        6,
    )
    assert (
        total["runs_failed"],
        total["runs_timed_out"],
        total["runs_unknown_outcome"],
    ) == (1, 1, 1)
    assert total["failure_or_timeout_rate"] == 2 / 6
    identities = {row["name"]: row for row in report["by_identity"]}
    models = {row["name"]: row for row in report["by_model"]}
    assert (identities["one"]["completed_tasks"], identities["one"]["runs_total"]) == (
        1,
        4,
    )
    assert identities["two"]["runs_timed_out"] == 1
    assert identities[None]["completed_tasks"] == 2
    assert models["model-a"]["completed_tasks"] == 1
    assert models[None]["completed_tasks"] == 2
    for groups in (identities, models):
        for metric in (
            "tasks_total",
            "completed_tasks",
            "runs_total",
            "runs_failed",
            "runs_timed_out",
        ):
            assert sum(row[metric] for row in groups.values()) == total[metric]


def test_billing_has_exact_dollars_and_separate_token_units():
    api = run(costUsd="0.123456789012345678901234567890", billingMode="api")
    api["usageJson"]["inputTokens"] = 30
    sub = run(costStatus="unpriced", costUsd="0", status="failed", errorCode="timeout")
    sub["inputTokens"] = 120
    report = aggregate(
        [bundle("a", [api, run(costUsd="1e-30"), sub, run(), run(billingMode="api")])],
        as_of=AS_OF,
    )
    billing = report["total"]["billing"]
    assert billing["api"]["cost_usd"] == "0.123456789012345678901234567891"
    assert billing["api"]["runs_reporting_cost"] == 2
    assert billing["api"]["runs"] == 3
    assert billing["subscription"]["cost_usd"] == "0"
    assert billing["subscription"]["tokens"] == {
        "input": 120,
        "output": None,
        "cached": None,
    }
    assert billing["api"]["tokens"]["input"] == 30
    assert billing["unknown"]["cost_usd"] is None
    assert report["total"]["runs_failed"] == 0
    assert report["total"]["runs_timed_out"] == 1


def review(day, state="REQUEST_CHANGES", login="bot"):
    return {
        "submitted_at": f"2026-01-{day:02d}T00:00:00Z",
        "state": state,
        "user": {"login": login},
    }


def test_reviews_count_first_approval_and_only_agent_catches_strictly_before_merge():
    measured = bundle(
        "a",
        [run()],
        merged_at=COMPLETE,
        agent_reviewers=["BoT"],
        reviews=[
            review(5, "APPROVED"),
            review(2, login="human"),
            review(3, "CHANGES_REQUESTED"),
            review(4, "COMMENT"),
            review(6),
            review(7),
            review(8),
        ],
    )
    unknown = bundle("b", [run()], merged_at=COMPLETE, reviews=[review(2)])
    empty = bundle("c", [run()], merged_at=COMPLETE, reviews=[], agent_reviewers=[])
    total = aggregate([measured, unknown, empty], as_of=AS_OF)["total"]
    assert total["review_rounds_to_approval"] == {
        "mean": 3.0,
        "max": 3,
        "tasks_measured": 1,
    }
    assert total["agent_review_catches"] == {"count": 2, "tasks_measured": 2}


def test_follow_up_denominators_require_full_windows_and_known_link_coverage():
    known = bundle(
        "known",
        [run()],
        follow_ups_observed_through=AS_OF.isoformat(),
        follow_up_fixes=[
            {"createdAt": "2026-01-14T00:00:00Z"},
            {"createdAt": "2026-01-14T00:00:00Z"},
        ],
    )
    late = bundle(
        "late",
        [run()],
        follow_ups_observed_through="2026-01-22T00:00:00Z",
        follow_up_fixes=[
            {"createdAt": COMPLETE},
            {"createdAt": "2026-01-21T00:00:00Z"},
        ],
    )
    partial = bundle(
        "partial",
        [run()],
        follow_ups_observed_through="2026-01-14T00:00:00Z",
        follow_up_fixes=[],
    )
    no_fixes = bundle(
        "clean",
        [run()],
        follow_ups_observed_through=AS_OF.isoformat(),
        follow_up_fixes=[],
    )
    unmeasured = bundle(
        "unmeasured", [run()], follow_ups_observed_through=AS_OF.isoformat()
    )
    total = aggregate([known, late, partial, no_fixes, unmeasured], as_of=AS_OF)[
        "total"
    ]
    assert total["follow_up_fix_rate"] == {
        "7d": {"tasks_measured": 4, "tasks_with_fixes": 1, "rate": 0.25},
        "14d": {"tasks_measured": 3, "tasks_with_fixes": 2, "rate": 2 / 3},
    }
    immature = aggregate([known], as_of=datetime.fromisoformat("2026-01-13T23:59:59Z"))[
        "total"
    ]
    assert immature["follow_up_fix_rate"]["7d"]["rate"] is None


@pytest.mark.parametrize(
    "bundles",
    [
        [bundle("missing", None)],
        [bundle("dup", []), bundle("dup", [])],
        [bundle("a", [run(id="same")]), bundle("b", [run(id="same")])],
        [bundle("nonfinite", [run(costUsd="NaN")])],
    ],
)
def test_rejects_missing_runs_duplicate_ids_and_nonfinite_cost(bundles):
    with pytest.raises(ValueError, match=r"complete runs|duplicate|finite"):
        aggregate(bundles, as_of=AS_OF)


def test_cli_preserves_json_number_precision_and_prints_table(tmp_path):
    path = tmp_path / "telemetry.json"
    encoded = json.dumps([bundle("a", [run(costUsd="EXACT")])]).replace(
        '"EXACT"', "0.012345678901234567890123456789"
    )
    path.write_text(encoded, encoding="utf-8")
    argv = [
        sys.executable,
        str(REPO / "campo"),
        "advisory",
        "telemetry",
        str(path),
        "--as-of",
        AS_OF.isoformat(),
    ]
    result = subprocess.run(  # noqa: S603 -- local Campo launcher
        [*argv, "--format", "json"],
        cwd=REPO,
        check=True,
        capture_output=True,
        text=True,
    )
    assert (
        json.loads(result.stdout)["total"]["billing"]["api"]["cost_usd"]
        == "0.012345678901234567890123456789"
    )
    table = subprocess.run(  # noqa: S603 -- local Campo launcher
        argv, cwd=REPO, check=True, capture_output=True, text=True
    ).stdout
    assert all(value in table for value in ("API USD", "Fix 14d", "model-a", "one"))
    assert path.read_text(encoding="utf-8") == encoded
