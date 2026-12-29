"""Synthetic tool calls and resumed turns on one issue."""

from datetime import datetime
from typing import Any

import pytest

from control_plane.advisory import identity
from control_plane.advisory.deliveries import _complete_run_metrics
from control_plane.advisory.trace import build_trace, render_markdown


def wake(provider: str, index: int, phase: str) -> dict[str, Any]:
    def snapshot(n: int) -> dict[str, Any]:
        counts = {"input_tokens": 60 * n, "output_tokens": 12 * n}
        if provider == "codex":
            counts.update(
                input_tokens=100 * n,
                cached_input_tokens=40 * n,
                reasoning_output_tokens=3 * n,
            )
        else:
            counts.update(cache_read_input_tokens=40 * n, cache_creation_input_tokens=0)
        return {
            "threadId": "thread",
            "runId": str(index),
            "provider": provider,
            "counters": counts,
        }

    return {
        "id": str(index),
        "phase": phase,
        "status": "failed" if index == 2 else "succeeded",
        "nativeBefore": snapshot(index - 1),
        "nativeAfter": snapshot(index),
        "gateway": {"input_tokens": 100, "cache_read_tokens": 40, "output_tokens": 12},
        "usageJson": {"inputTokens": 60, "cachedInputTokens": 40, "outputTokens": 12},
    }


@pytest.mark.parametrize("provider", ["codex", "claude"])
def test_resumes(provider: str) -> None:
    runs = [
        wake(provider, i, p)
        for i, p in enumerate(["execution", "coordination", "review"], 1)
    ]
    # First call and two tool results. Only the final response reaches Hermes.
    calls = [30, 50, 20]
    assert sum(calls) == runs[0]["gateway"]["input_tokens"]
    runs[0]["gateway"]["input_tokens"] = calls[-1]
    runs[0]["gateway"]["cache_read_tokens"] = 0
    runs[0]["usageJson"].update(inputTokens=20, cachedInputTokens=0)
    runs[1].pop("gateway")
    runs[1].pop("usageJson")
    runs[2]["gateway"].update(input_tokens=300, cache_read_tokens=120)
    result = build_trace({"issue": {}, "runs": [*runs, runs[2]]})
    assert result["measured_tokens"]["runs_total"] == 3
    report = result["accounting"]
    first, failed, last = report["runs"]
    assert first["uncached"] == {
        "native": 60,
        "gateway": 20,
        "ledger": 20,
        "status": "mismatch",
    }
    assert failed["cached"]["status"] == "incomplete"
    assert last["uncached"]["native"] == 60
    assert last["uncached"]["gateway"] == 180
    assert last["uncached"]["status"] == "mismatch"
    assert last["reasoning"]["native"] == (3 if provider == "codex" else None)
    assert report["coverage"]["generated"]["matched"] == 2
    assert report["coverage"]["reasoning"]["matched"] == 0
    assert report["phases"]["coordination"]["runs"] == 1
    assert report["phases"]["execution"]["uncached"]["ledger"] == 20


@pytest.mark.parametrize("problem", ["reset", "thread", "window", "cache"])
def test_incomparable(problem: str) -> None:
    run = wake("codex", 2, "review")
    if problem == "reset":
        run["nativeAfter"]["counters"]["output_tokens"] = 1
    elif problem == "thread":
        run["nativeAfter"]["threadId"] = "other"
    elif problem == "window":
        run["nativeBefore"]["runId"] = "1"
    else:
        run["gateway"]["cache_read_tokens"] = 101
    report = build_trace({"issue": {}, "runs": [run]})["accounting"]
    assert report["coverage"]["uncached"]["incomparable"] == 1


def test_coverage_and_partial_wakes() -> None:
    run = wake("codex", 1, "coordination")
    run["gateway"]["reasoning_tokens"] = 3
    run["reasoningTokens"] = 3
    extra = {"id": "next", "phase": "coordination", "outputTokens": 0}
    report = build_trace({"issue": {}, "runs": [run, extra]})["accounting"]
    assert report["phases"]["coordination"]["runs"] == 2
    assert report["reporting"]["generated"] == {"native": 1, "gateway": 1, "ledger": 2}
    assert report["coverage"]["reasoning"]["matched"] == 1
    assert report["coverage"]["generated"]["incomplete"] == 1
    with pytest.raises(ValueError, match="conflicting"):
        build_trace({"issue": {}, "runs": [run, dict(run, reasoningTokens=4)]})


def test_claude_cache_creation_is_not_a_read() -> None:
    run = wake("claude", 1, "execution")
    run["nativeAfter"]["counters"].update(
        input_tokens=50, cache_creation_input_tokens=10
    )
    report = build_trace({"issue": {}, "runs": [run]})["accounting"]
    assert report["coverage"]["uncached"]["matched"] == 1
    assert report["coverage"]["cached"]["matched"] == 1


@pytest.mark.parametrize("provider", ["codex", "claude"])
def test_gap_between_wakes(provider: str) -> None:
    runs = [wake(provider, i, "execution") for i in (1, 5)]
    trace = build_trace({"issue": {}, "runs": runs})
    last = trace["accounting"]["runs"][1]
    assert last["uncached"]["status"] == "incomplete"
    assert last["boundary"]["status"] == "gap"
    assert last["boundary"]["change"]["uncached"] == 180
    assert last["boundary"]["change"]["cached"] == 120
    assert "gap" in render_markdown(trace)


def test_repeated_window_does_not_count_twice() -> None:
    first, repeat = [wake("codex", i, "execution") for i in (1, 2)]
    for key in ("nativeBefore", "nativeAfter"):
        repeat[key]["counters"] = first[key]["counters"]
    report = build_trace({"issue": {}, "runs": [first, repeat]})["accounting"]
    assert report["coverage"]["uncached"]["incomparable"] == 1
    assert report["runs"][1]["boundary"]["status"] == "overlap"
    assert report["phases"]["execution"]["uncached"]["native"] == 60


def test_claude_reset_hidden_by_writes() -> None:
    run = wake("claude", 1, "execution")
    run["nativeBefore"]["counters"].update(input_tokens=50)
    run["nativeAfter"]["counters"].update(
        input_tokens=10, cache_creation_input_tokens=100
    )
    report = build_trace({"issue": {}, "runs": [run]})["accounting"]
    assert report["coverage"]["uncached"]["incomparable"] == 1


@pytest.mark.parametrize("missing", ["inputTokens", "outputTokens"])
def test_partial_run_is_not_complete(missing: str) -> None:
    stamp = "2026-01-01T00:00:00Z"
    runs: list[dict[str, Any]] = [
        {"agentId": "a", "createdAt": stamp, "inputTokens": 100, "outputTokens": n}
        for n in (10, 5)
    ]
    del runs[1][missing]
    bundle = {"issue": {"id": "i"}, "runs": runs}
    assert identity.run_tokens(runs) == "unknown"
    assert (
        _complete_run_metrics(bundle, "a", datetime.fromisoformat(stamp))["tokens"]
        is None
    )
    assert build_trace(bundle)["measured_tokens"]["runs_reporting"] == 1


def test_boundaries_follow_provider_and_thread_across_phases() -> None:
    runs = [
        wake("codex", 1, "execution"),
        wake("claude", 2, "review"),
        wake("codex", 3, "execution"),
        wake("codex", 4, "coordination"),
    ]
    for key in ("nativeBefore", "nativeAfter"):
        runs[2][key]["threadId"] = "other"
    rows = build_trace({"issue": {}, "runs": runs})["accounting"]["runs"]
    assert all("boundary" not in row for row in rows[:3])
    assert rows[3]["boundary"]["previousRunId"] == "1"
    assert rows[3]["boundary"]["status"] == "gap"


@pytest.mark.parametrize("provider", ["codex", "claude"])
@pytest.mark.parametrize("bad_value", [-1, True, "12", 1.5])
@pytest.mark.parametrize("snapshot_key", ["nativeBefore", "nativeAfter"])
def test_corrupt_native_counters_are_incomparable_and_keep_endpoint(
    provider: str, bad_value: Any, snapshot_key: str
) -> None:
    first = wake(provider, 1, "execution")
    corrupt = wake(provider, 2, "execution")
    corrupt[snapshot_key]["counters"]["output_tokens"] = bad_value
    after_corrupt = wake(provider, 3, "execution")
    report = build_trace({"issue": {}, "runs": [first, corrupt, after_corrupt]})[
        "accounting"
    ]
    row = report["runs"][1]
    assert all(
        row[field]["status"] == "incomparable"
        for field in row
        if field
        in (
            "uncached",
            "cached",
            "generated",
            "reasoning",
        )
    )
    assert row["generated"]["native"] is None
    # Third wake must compare against run 1 (the last valid endpoint), not run 2.
    third = report["runs"][2]
    assert third["boundary"]["previousRunId"] == "1"
    assert third["boundary"]["status"] == "gap"
    assert report["phases"]["execution"]["generated"]["native"] == 24


@pytest.mark.parametrize("bad_value", [-5, False, "bad", 2.5])
def test_corrupt_gateway_counters_are_incomparable_and_excluded_from_totals(
    bad_value: Any,
) -> None:
    first = wake("codex", 1, "execution")
    bad = wake("codex", 2, "execution")
    bad["gateway"]["output_tokens"] = bad_value
    report = build_trace({"issue": {}, "runs": [first, bad]})["accounting"]
    row = report["runs"][1]
    for field in ("uncached", "cached", "generated", "reasoning"):
        assert row[field]["status"] == "incomparable"
        assert row[field]["gateway"] is None
    assert report["phases"]["execution"]["generated"]["gateway"] == 12
    assert report["phases"]["execution"]["uncached"]["gateway"] == 60


@pytest.mark.parametrize(
    ("before_val", "after_val"),
    [
        ("bad", None),
        (None, [1]),
        ("bad", {"provider": "codex", "counters": {}}),
        ({"provider": "codex", "counters": {"output_tokens": -1}}, None),
    ],
)
def test_malformed_or_single_half_corrupt_native_snapshot_is_incomparable(
    before_val: Any, after_val: Any
) -> None:
    first = wake("codex", 1, "execution")
    bad = wake("codex", 2, "execution")
    bad["nativeBefore"] = before_val
    bad["nativeAfter"] = after_val
    after = wake("codex", 3, "execution")
    report = build_trace({"issue": {}, "runs": [first, bad, after]})["accounting"]
    row = report["runs"][1]
    for field in ("uncached", "cached", "generated", "reasoning"):
        assert row[field]["status"] == "incomparable"
        assert row[field]["native"] is None
    assert report["runs"][2]["boundary"]["previousRunId"] == "1"


@pytest.mark.parametrize(
    "bad_run_patch",
    [
        {"usageJson": "bad"},
        {"usageJson": {"inputTokens": -1, "outputTokens": 12}},
        {"usageJson": {"cachedInputTokens": True, "outputTokens": 12}},
        {"usageJson": {"outputTokens": "12"}},
        {"usageJson": {"reasoningTokens": -3}},
        {"outputTokens": -2, "usageJson": {}},
        {"reasoningTokens": True, "usageJson": {}},
        {"outputTokens": "bad", "usageJson": {}},
    ],
)
def test_corrupt_ledger_data_is_incomparable_and_excluded_from_totals(
    bad_run_patch: dict[str, Any],
) -> None:
    first = wake("codex", 1, "execution")
    bad = wake("codex", 2, "execution")
    bad.update(bad_run_patch)
    report = build_trace({"issue": {}, "runs": [first, bad]})["accounting"]
    row = report["runs"][1]
    for field in ("uncached", "cached", "generated", "reasoning"):
        assert row[field]["status"] == "incomparable"
        assert row[field]["ledger"] is None
    assert report["reporting"]["generated"]["ledger"] == 1
    assert report["phases"]["execution"]["generated"]["ledger"] == 12
    assert report["phases"]["execution"]["uncached"]["ledger"] == 60


def test_impossible_gateway_receipt_clears_all_gateway_fields() -> None:
    first = wake("codex", 1, "execution")
    impossible = wake("codex", 2, "execution")
    impossible["gateway"] = {
        "input_tokens": 10,
        "cache_read_tokens": 25,
        "output_tokens": 12,
        "reasoning_tokens": 3,
    }
    report = build_trace({"issue": {}, "runs": [first, impossible]})["accounting"]
    row = report["runs"][1]
    for field in ("uncached", "cached", "generated", "reasoning"):
        assert row[field]["status"] == "incomparable"
        assert row[field]["gateway"] is None
    assert report["reporting"]["generated"]["gateway"] == 1
    assert report["reporting"]["reasoning"]["gateway"] == 0
    assert report["phases"]["execution"]["generated"]["gateway"] == 12
    assert report["phases"]["execution"]["reasoning"]["gateway"] is None


@pytest.mark.parametrize("target", ["nativeBefore", "nativeAfter"])
@pytest.mark.parametrize("empty_value", [{}, "omit"])
def test_missing_or_empty_counters_are_incomparable_and_keep_endpoint(
    target: str, empty_value: Any
) -> None:
    first = wake("codex", 1, "execution")
    missing = wake("codex", 2, "execution")
    if empty_value == "omit":
        missing[target].pop("counters")
    else:
        missing[target]["counters"] = empty_value
    overlap = wake("codex", 1, "execution")
    overlap["id"] = "3"
    overlap["nativeBefore"]["runId"] = overlap["nativeAfter"]["runId"] = "3"
    report = build_trace({"issue": {}, "runs": [first, missing, overlap]})["accounting"]
    assert report["runs"][1]["generated"]["status"] == "incomparable"
    assert report["runs"][2]["generated"]["status"] == "incomparable"
    assert report["runs"][2]["boundary"]["previousRunId"] == "1"
    assert report["runs"][2]["boundary"]["status"] == "overlap"

    gapped = wake("codex", 5, "execution")
    gap_report = build_trace({"issue": {}, "runs": [first, missing, gapped]})[
        "accounting"
    ]
    assert gap_report["runs"][2]["boundary"]["previousRunId"] == "1"
    assert gap_report["runs"][2]["boundary"]["status"] == "gap"
    assert gap_report["runs"][2]["uncached"]["status"] == "incomplete"


@pytest.mark.parametrize("provider", ["codex", "claude"])
def test_partial_counters_preserve_unverified_endpoint_groups(provider: str) -> None:
    first = wake(provider, 1, "execution")
    partial = wake(provider, 2, "execution")
    partial["nativeBefore"]["counters"] = {"output_tokens": 12}
    partial["nativeAfter"]["counters"] = {"output_tokens": 24}
    overlap = wake(provider, 1, "execution")
    overlap["id"] = "3"
    overlap["nativeBefore"]["runId"] = overlap["nativeAfter"]["runId"] = "3"
    report = build_trace({"issue": {}, "runs": [first, partial, overlap]})["accounting"]
    assert report["runs"][2]["boundary"]["status"] == "overlap"
    assert report["runs"][2]["uncached"]["status"] == "incomparable"

    gapped = wake(provider, 5, "execution")
    gap_report = build_trace({"issue": {}, "runs": [first, partial, gapped]})[
        "accounting"
    ]
    assert gap_report["runs"][2]["boundary"]["status"] == "gap"
    assert gap_report["runs"][2]["uncached"]["status"] == "incomplete"


def test_backward_after_counter_when_before_omits_it_is_overlap() -> None:
    first = wake("codex", 1, "execution")
    bad = wake("codex", 2, "execution")
    bad["nativeBefore"]["counters"].pop("output_tokens")
    bad["nativeAfter"]["counters"]["output_tokens"] = 5
    report = build_trace({"issue": {}, "runs": [first, bad]})["accounting"]
    row = report["runs"][1]
    assert row["generated"]["status"] == "incomparable"
    assert row["boundary"]["previousRunId"] == "1"
    assert row["boundary"]["status"] == "overlap"
