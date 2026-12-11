"""M3.2-R3: the pure ranking selector and its explanation."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from control_plane.routing.selector import SCORE_SCHEMA, select

NOW = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)


def pool(**over: object) -> dict[str, Any]:
    base: dict[str, Any] = {
        "name": "engineer",
        "default_tier": "standard",
        "max_open": {"junior": 1, "standard": 3, "senior": 3},
    }
    base.update(over)
    return base


def member(
    identity: str,
    seniority: str = "standard",
    open_count: int = 0,
    last_routed: str | None = None,
) -> dict[str, Any]:
    return {
        "identity": identity,
        "seniority": seniority,
        "open": open_count,
        "last_routed": last_routed,
    }


def stamp(hours_ago: float) -> str:
    return (NOW - timedelta(hours=hours_ago)).isoformat()


def snapshot(scores: dict[str, Any], age_hours: float = 1.0) -> dict[str, Any]:
    return {
        "schema": SCORE_SCHEMA,
        "generated_at": stamp(age_hours),
        "scores": scores,
    }


def record(n: int, score: float | None) -> dict[str, Any]:
    return {"n": n, "score": score}


def chosen(result: dict[str, Any]) -> object:
    return result["selected"]


def test_lowest_sufficient_seniority_wins() -> None:
    result = select(
        {},
        [member("senior-one", "senior"), member("standard-one", "standard")],
        {},
        None,
        pool(),
    )
    assert chosen(result) == "standard-one"
    assert result["ranking"] == ["standard-one", "senior-one"]
    assert result["reason"] == "selected"


def test_below_tier_member_is_not_a_candidate() -> None:
    result = select(
        {},
        [
            member("junior-one", "junior"),
            member("standard-one", "standard", open_count=2),
        ],
        {},
        None,
        pool(),
    )
    assert chosen(result) == "standard-one"
    status = {c["identity"]: c["status"] for c in result["candidates"]}
    assert status == {"junior-one": "below_tier", "standard-one": "candidate"}


def test_only_below_tier_members_means_nobody_eligible() -> None:
    result = select({}, [member("junior-one", "junior")], {}, None, pool())
    assert chosen(result) is None
    assert result["reason"] == "no_eligible_member"
    assert result["ranking"] == []


def test_ticket_tier_label_overrides_the_pool_default() -> None:
    result = select(
        {"tier": "senior"},
        [member("standard-one", "standard"), member("senior-one", "senior")],
        {},
        None,
        pool(),
    )
    assert chosen(result) == "senior-one"
    assert result["tier"] == "senior"


def test_member_at_max_open_is_excluded() -> None:
    result = select(
        {},
        [
            member("full", "standard", open_count=3),
            member("free", "standard", open_count=1),
        ],
        {},
        None,
        pool(),
    )
    assert chosen(result) == "free"
    status = {c["identity"]: c["status"] for c in result["candidates"]}
    assert status["full"] == "over_max_open"


def test_fewest_open_tickets_breaks_the_seniority_tie() -> None:
    result = select(
        {},
        [
            member("busy", "standard", open_count=2),
            member("idle", "standard", open_count=0),
        ],
        {},
        None,
        pool(),
    )
    assert result["ranking"] == ["idle", "busy"]


def test_track_record_decile_orders_peers() -> None:
    scores = {"engineer": {"low": record(7, 0.36), "high": record(9, 0.62)}}
    result = select(
        {},
        [member("low"), member("high")],
        {},
        snapshot(scores),
        pool(),
        now=NOW,
    )
    assert result["ranking"] == ["high", "low"]
    assert result["track_record"] == {"applied": True, "skip_reasons": []}


def test_decile_difference_under_one_tenth_falls_through_to_recency() -> None:
    # 0.61 and 0.68 both floor to 6, so the older route wins despite a lower score.
    scores = {"engineer": {"recent": record(9, 0.68), "stale": record(9, 0.61)}}
    result = select(
        {},
        [
            member("recent", last_routed=stamp(2)),
            member("stale", last_routed=stamp(30)),
        ],
        {},
        snapshot(scores),
        pool(),
        now=NOW,
    )
    assert result["ranking"] == ["stale", "recent"]


def test_fewer_than_five_deliveries_is_neutral() -> None:
    scores = {"engineer": {"rookie": record(4, None), "veteran": record(9, 0.5)}}
    result = select(
        {},
        [
            member("rookie", last_routed=stamp(1)),
            member("veteran", last_routed=stamp(5)),
        ],
        {},
        snapshot(scores),
        pool(),
        now=NOW,
    )
    # one neutral member skips the key for the whole group: recency decides.
    assert result["ranking"] == ["veteran", "rookie"]
    assert result["track_record"]["applied"] is False
    assert result["track_record"]["skip_reasons"] == ["neutral_member"]


def test_a_neutral_member_skips_the_key_for_the_whole_tied_group() -> None:
    scores = {"engineer": {"neutral": record(4, None), "sharp": record(9, 0.99)}}
    result = select(
        {},
        [
            member("neutral", last_routed=stamp(50)),
            member("sharp", last_routed=stamp(1)),
        ],
        {},
        snapshot(scores),
        pool(),
        now=NOW,
    )
    # the high score does not win because the group contains a neutral member.
    assert result["ranking"] == ["neutral", "sharp"]
    assert result["track_record"] == {
        "applied": False,
        "skip_reasons": ["neutral_member"],
    }


def test_the_key_is_used_when_no_member_is_neutral() -> None:
    scores = {"engineer": {"a": record(5, 0.2), "b": record(5, 0.8)}}
    result = select(
        {},
        [member("a", last_routed=stamp(1)), member("b", last_routed=stamp(9))],
        {},
        snapshot(scores),
        pool(),
        now=NOW,
    )
    assert result["ranking"] == ["b", "a"]
    assert result["track_record"] == {"applied": True, "skip_reasons": []}


def test_missing_snapshot_is_neutral_and_named() -> None:
    result = select(
        {},
        [member("a", last_routed=stamp(3)), member("b", last_routed=stamp(1))],
        {},
        None,
        pool(),
        now=NOW,
    )
    assert result["snapshot"]["status"] == "missing"
    assert result["track_record"] == {
        "applied": False,
        "skip_reasons": ["snapshot_missing"],
    }
    assert result["ranking"] == ["a", "b"]


def test_stale_snapshot_is_neutral_and_reports_its_age() -> None:
    scores = {"engineer": {"a": record(9, 0.9), "b": record(9, 0.1)}}
    result = select(
        {},
        [member("a", last_routed=stamp(8)), member("b", last_routed=stamp(1))],
        {},
        snapshot(scores, age_hours=72),
        pool(),
        now=NOW,
    )
    assert result["snapshot"]["status"] == "stale"
    assert result["snapshot"]["age_seconds"] == 72 * 3600
    assert result["track_record"]["skip_reasons"] == ["snapshot_stale"]
    assert result["ranking"] == ["a", "b"]


def test_snapshot_inside_the_window_is_used() -> None:
    scores = {"engineer": {"a": record(9, 0.9), "b": record(9, 0.1)}}
    result = select(
        {},
        [member("a", last_routed=stamp(8)), member("b", last_routed=stamp(1))],
        {},
        snapshot(scores, age_hours=47),
        pool(),
        now=NOW,
    )
    assert result["snapshot"]["status"] == "ok"
    assert result["ranking"] == ["a", "b"]
    assert result["track_record"]["applied"] is True


def test_another_schema_is_neutral_and_named() -> None:
    metrics = {
        "schema": "campo-identity-score/2",
        "generated_at": stamp(1),
        "scores": {},
    }
    result = select(
        {},
        [member("a", last_routed=stamp(4)), member("b", last_routed=stamp(1))],
        {},
        metrics,
        pool(),
        now=NOW,
    )
    assert result["snapshot"]["status"] == "schema_mismatch"
    assert result["track_record"]["skip_reasons"] == ["schema_mismatch"]
    assert result["ranking"] == ["a", "b"]


def test_never_routed_goes_first() -> None:
    result = select(
        {},
        [member("routed", last_routed=stamp(1)), member("fresh")],
        {},
        None,
        pool(),
    )
    assert result["ranking"] == ["fresh", "routed"]


def test_identity_slug_keeps_the_order_total() -> None:
    result = select(
        {},
        [member("carol"), member("alice"), member("bob")],
        {},
        None,
        pool(),
    )
    assert result["ranking"] == ["alice", "bob", "carol"]
    assert chosen(result) == "alice"


def test_the_score_never_changes_eligibility_or_seniority() -> None:
    # a senior with a perfect score must not outrank the lowest sufficient tier,
    # and a member over max_open is excluded however good its record is.
    scores = {
        "engineer": {
            "senior-sharp": record(20, 1.0),
            "standard-ok": record(5, 0.1),
            "standard-full": record(20, 1.0),
        }
    }
    result = select(
        {},
        [
            member("senior-sharp", "senior"),
            member("standard-ok", "standard", open_count=1),
            member("standard-full", "standard", open_count=3),
        ],
        {},
        snapshot(scores),
        pool(),
        now=NOW,
    )
    assert chosen(result) == "standard-ok"
    status = {c["identity"]: c["status"] for c in result["candidates"]}
    assert status["standard-full"] == "over_max_open"


def test_unavailable_member_is_skipped() -> None:
    result = select(
        {},
        [member("paused"), member("ready")],
        {"paused": False},
        None,
        pool(),
    )
    assert chosen(result) == "ready"
    status = {c["identity"]: c["status"] for c in result["candidates"]}
    assert status["paused"] == "unavailable"


def test_everyone_unavailable_is_reported() -> None:
    result = select({}, [member("paused")], {"paused": False}, None, pool())
    assert chosen(result) is None
    assert result["reason"] == "no_available_member"


def test_empty_pool_is_reported() -> None:
    result = select({}, [], {}, None, pool())
    assert chosen(result) is None
    assert result["reason"] == "no_members"


def test_explanation_shows_n_score_and_snapshot_age() -> None:
    scores = {"engineer": {"a": record(7, 0.42)}}
    result = select(
        {}, [member("a")], {}, snapshot(scores, age_hours=2), pool(), now=NOW
    )
    candidate = result["candidates"][0]
    assert candidate["n"] == 7
    assert candidate["score"] == 0.42
    assert candidate["decile"] == 4
    assert result["snapshot"]["age_seconds"] == 2 * 3600
    assert result["schema"] == "campo-routing-select/1"


@pytest.mark.parametrize(
    ("members", "message"),
    [
        ([{"seniority": "standard", "open": 0}], "needs an identity"),
        (
            [{"identity": "a", "seniority": "lead", "open": 0}],
            "seniority must be one of",
        ),
        (
            [{"identity": "a", "seniority": "standard", "open": -1}],
            "open must be a non-negative integer",
        ),
        (
            [
                {
                    "identity": "a",
                    "seniority": "standard",
                    "open": 0,
                    "last_routed": "yesterday",
                }
            ],
            "ISO timestamp",
        ),
        (
            [
                {"identity": "a", "seniority": "standard", "open": 0},
                {"identity": "a", "seniority": "standard", "open": 0},
            ],
            "duplicate member",
        ),
    ],
)
def test_malformed_members_are_rejected(
    members: list[dict[str, Any]], message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        select({}, members, {}, None, pool())


def test_malformed_pool_is_rejected() -> None:
    with pytest.raises(ValueError, match="max_open"):
        select({}, [], {}, None, pool(max_open={"standard": 1}))
    with pytest.raises(ValueError, match="default_tier"):
        select({}, [], {}, None, pool(default_tier="lead"))


def test_malformed_availability_is_rejected() -> None:
    with pytest.raises(ValueError, match="availability"):
        select({}, [member("a")], {"a": "yes"}, None, pool())


@pytest.mark.parametrize(
    "entry", [record(5, 1.5), record(4, 0.9), {"n": "many", "score": 0.5}]
)
def test_malformed_score_entries_neutralize_the_entire_snapshot(entry: Any) -> None:
    metrics = snapshot(
        {"unrelated-pool": {"a": entry}, "engineer": {"z": record(9, 0.9)}}
    )
    result = select({}, [member("a"), member("z")], {}, metrics, pool(), now=NOW)
    assert result["ranking"] == ["a", "z"]
    assert result["track_record"]["skip_reasons"] == ["snapshot_invalid"]
    assert all(row["score"] is None for row in result["candidates"])


@pytest.mark.parametrize(
    ("score", "decile"),
    [
        (0.0, 0),
        (0.2999, 2),
        (0.3, 3),
        (0.5999, 5),
        (0.6, 6),
        (0.6999, 6),
        (0.7, 7),
        (1.0, 10),
    ],
)
def test_score_decile_uses_the_four_decimal_wire_value(score, decile):
    metrics = snapshot({"engineer": {"a": record(5, score)}})
    result = select({}, [member("a")], {}, metrics, pool(), now=NOW)
    assert result["candidates"][0]["decile"] == decile
