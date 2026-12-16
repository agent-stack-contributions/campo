"""Exercise the complete evidence-to-private-cache path with synthetic deliveries."""

import fcntl
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from control_plane import identity_score
from control_plane.advisory import identity, scores
from control_plane.advisory.deliveries import check_regression

NOW = datetime(2026, 12, 10, 12, tzinfo=UTC)
AGENT = "00000000-0000-4000-8000-000000000001"
LOGIN = "pc-" + AGENT.replace("-", "")


def ago(days=0, **kwargs):
    return (NOW - timedelta(days=days, **kwargs)).isoformat()


def evidence(pr: int, state: str | None = "APPROVED", **extra: Any) -> dict[str, Any]:
    return {
        "pull": {
            "number": pr,
            "user": {"login": LOGIN},
            "created_at": ago(30),
            "merged": True,
            "merged_at": ago(20),
        },
        "labels": ["pool:engineer", "tier:senior" if pr % 2 else "tier:standard"],
        "agents": {
            AGENT: {
                "campoIdentity": "synthetic",
                "campoRole": "qa",
                "campoModel": "model-x",
            }
        },
        "reviews": [
            {
                "state": state,
                "user": {"login": "reviewer"},
                "submitted_at": ago(21),
                "dismissed": True,
            }
        ]
        if state
        else [],
    } | extra


def collection(bundles, **extra):
    return {"as_of": ago(), "complete": True, "bundles": bundles} | extra


def result_for(m, good, unknown):
    states = ["APPROVED"] * good + ["REQUEST_CHANGES"] * (m - good) + [None] * unknown
    bundles = [evidence(i, state) for i, state in enumerate(states, 1)]
    return scores.evaluate(collection(bundles))["score_snapshot"]["scores"]["engineer"][
        "synthetic"
    ]


@pytest.mark.parametrize(
    ("measured", "good", "unknown", "expected"),
    [
        (4, 4, 0, None),
        (5, 0, 0, 0.0),
        (8, 8, 2, 0.6756),
        (7, 7, 3, None),
    ],
)
def test_score_floor_and_survivorship_boundary(measured, good, unknown, expected):
    assert result_for(measured, good, unknown) == {"n": measured, "score": expected}


def test_score_monotonicity_and_telemetry_separation():
    assert result_for(7, 5, 0)["score"] <= result_for(6, 5, 0)["score"]
    assert result_for(7, 6, 0)["score"] >= result_for(6, 5, 0)["score"]
    bundles = [evidence(i) for i in range(1, 6)]
    expected = scores.evaluate(collection(bundles))["score_snapshot"]
    bundle = bundles[0]
    bundle.update(
        issue={"id": "synthetic-issue"},
        runs=[
            {"agentId": AGENT, "createdAt": ago(21), "costUsd": "0.10"},
            {"agentId": AGENT, "createdAt": ago(22), "costUsd": "0.20"},
            {"agentId": "other", "createdAt": ago(21), "costUsd": 123},
        ],
        followups=[{"created_at": ago(13)}, {"created_at": ago(13, seconds=-1)}],
        owner_catches=[{"created_at": ago(6)}],
        head_pushes=[],
        body="not exported",
    )
    report = scores.evaluate(collection(list(reversed(bundles))))
    row = report["deliveries"][0]
    assert report["score_snapshot"] == expected
    assert row["cost_usd"] == 0.3
    assert row["telemetry"] == {
        "rounds_to_approval": 1,
        "review_iterations": 1,
        "agent_catches": 0,
        "owner_caught": 1,
        "rework_7d": 1,
        "rework_14d": 2,
        "attention_minutes": None,
    }
    assert '"body"' not in json.dumps(report)
    del bundle["runs"][0]["costUsd"]
    assert scores.evaluate(collection(bundles))["deliveries"][0]["cost_usd"] is None


@pytest.mark.parametrize(
    ("head", "base", "expected"),
    [
        ("success", "error", (False, None)),
        ("failure", "success", (True, None)),
        ("error", "failure", (None, "baseline_failing")),
        ("failure", "pending", (None, "base_unknown")),
        ("pending", "success", (None, "head_pending")),
        (None, "success", (None, "head_unknown")),
    ],
)
def test_outcome_uses_check_regression_not_raw_ci(head, base, expected):
    statuses = {
        key: [{"context": "campo/check", "state": state, "at": ago(20)}]
        for key, state in (("head", head), ("merge_base", base))
        if state
    }
    assert check_regression({"statuses": statuses}, NOW) == expected


def test_classification_excludes_person_and_drafts_and_counts_abandoned():
    a, b, c, d = (evidence(i, None) for i in range(1, 5))
    for bundle in (a, b, c):
        bundle["pull"].update(merged=False, closed_at=ago(20))
    b.update(issue={"identifier": "SYN-2", "status": "done"})
    c["pull"]["title"] = "[WIP] probe"
    d["pull"]["user"]["login"] = "human"
    records = scores.evaluate(collection([d, c, b, a]))["deliveries"]
    assert records[0]["outcome"] == "abandoned"
    assert records[0]["clean"] is False
    assert records[1]["outcome"] == "landed_elsewhere"
    assert records[1]["clean"] is None
    assert records[2]["outcome"] == "not_delivery"
    assert records[3]["unattributed"] == "author_not_agent"


def test_self_review_does_not_count_and_future_facts_do_not_change_evaluation():
    bundle = evidence(1, None)
    report = scores.evaluate(collection([bundle]))
    bundle["reviews"] = [
        {"state": "APPROVED", "user": {"login": LOGIN}, "submitted_at": ago(21)},
        {"state": "APPROVED", "user": {"login": "reviewer"}, "submitted_at": ago(-1)},
    ]
    assert scores.evaluate(collection([bundle])) == report


@pytest.mark.parametrize(
    "patch",
    [
        None,
        [],
        {"scores": []},
        {"generated_at": "2026-12-10 12:00:00Z"},
        {"scores": {"engineer": {"a": {"n": 5.0, "score": 0.2}}}},
        {"scores": {"engineer": {"a": {"n": True, "score": None}}}},
        {"scores": {"engineer": {"a": {"n": 5, "score": float("nan")}}}},
        {"scores": {"engineer": {"a": {"n": 5, "score": float("inf")}}}},
        {"scores": {"engineer": {"a": {"n": 5, "score": -0.1}}}},
    ],
)
def test_invalid_snapshot_is_neutral(patch):
    valid = scores.evaluate(collection([]))["score_snapshot"]
    assert (
        identity_score.validate(
            valid | patch if isinstance(patch, dict) else patch, NOW
        ).reason
        == "snapshot_invalid"
    )


@pytest.mark.parametrize(
    ("seconds", "status"),
    [
        (-301, "future"),
        (-300, "ok"),
        (172799, "ok"),
        (172800, "stale"),
    ],
)
def test_snapshot_has_exact_age_boundaries(seconds, status):
    raw = scores.evaluate(collection([], as_of=ago(seconds=seconds)))["score_snapshot"]
    assert identity_score.validate(raw, NOW).status == status


def test_publish_is_fail_closed_atomic_and_limited(tmp_path, monkeypatch):
    path = tmp_path / identity_score.FILENAME
    old = scores.evaluate(collection([], as_of=ago(hours=6)))
    new = scores.evaluate(collection([evidence(1)]))
    before_due = NOW - timedelta(seconds=1)
    assert scores.publish(tmp_path, old, before_due) == "snapshot_written"
    assert path.stat().st_mode & 0o777 == 0o600
    original = path.read_bytes()
    assert scores.publish(tmp_path, new, before_due) == "refresh_not_due"
    incomplete = scores.evaluate(collection([], complete=False))
    assert "score_snapshot" not in incomplete
    assert scores.publish(tmp_path, incomplete, NOW) == "collection_incomplete"
    with path.with_suffix(".lock").open("w") as held:
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert scores.publish(tmp_path, new, NOW) == "refresh_skipped_locked"
    with monkeypatch.context() as context:

        def fail(*_args):
            raise OSError("simulated rename interruption")

        context.setattr(Path, "replace", fail)
        with pytest.raises(OSError, match="interruption"):
            scores.publish(tmp_path, new, NOW)
        assert path.read_bytes() == original
    assert scores.publish(tmp_path, new, NOW) == "snapshot_written"
    assert json.loads(path.read_bytes()) == new["score_snapshot"]


def test_existing_exporter_publishes_and_refuses_incomplete_input(tmp_path, capsys):
    source = tmp_path / "collection.json"
    now = datetime.now(UTC).isoformat()
    source.write_text(json.dumps(collection([evidence(1)], as_of=now)))
    args = [str(source), "--format", "json", "--snapshot-directory", str(tmp_path)]
    identity.main(args)
    output = json.loads(capsys.readouterr().out)
    path = tmp_path / identity_score.FILENAME
    assert json.loads(path.read_text()) == output["score_snapshot"]
    source.write_text(json.dumps(collection([], as_of=now, complete=False)))
    with pytest.raises(SystemExit) as error:
        identity.main(args)
    assert error.value.code == 3
    assert json.loads(path.read_text()) == output["score_snapshot"]
