import json
from pathlib import Path

import pytest

from control_plane.advisory import trace

ISSUE = {
    "identifier": "CAM-1",
    "title": "Demo",
    "startedAt": "2026-01-01T00:00:00.000Z",
    "completedAt": "2026-01-01T01:00:00.000Z",
}
RUNS = [
    {"agentId": "a1", "costUsd": "0.25", "usageJson": {"model": "m1", "provider": "p"}},
    {"agentId": "a1", "costUsd": None, "usageJson": {"model": "m1"}},
    {"agentId": "a2", "costUsd": 0.5, "usageJson": None},
]
COMMENTS = [
    {"authorUserId": "u"},
    {"authorAgentId": "a1"},
    {"authorUserId": "u", "authorAgentId": "a1"},
]
REVIEWS = [
    {"state": "REQUEST_CHANGES", "user": {"login": "q"}, "submitted_at": "t"},
    {"state": "COMMENT", "user": {"login": "q"}},
    {"state": "APPROVED"},
]


def test_full_trace() -> None:
    result = trace.build_trace(
        {
            "issue": ISSUE,
            "runs": RUNS,
            "comments": COMMENTS,
            "reviews": REVIEWS,
            "agent_names": {"a1": "Eng"},
        }
    )
    assert result["task"] == {"id": "CAM-1", "title": "Demo"}
    assert result["elapsed_seconds"] == 3600
    assert result["owner_relay_count"] == 1
    assert result["billed_usd"] == {"usd": 0.75, "runs_reporting": 2, "runs_total": 3}
    assert result["reviews"]["rounds"] == 2
    assert result["reviews"]["verdicts"][1]["reviewer"] == "unknown"
    assert [(a["agent_name"], a["model"], a["runs"]) for a in result["agents"]] == [
        ("Eng", "m1", 1),
        ("Eng", "m1", 1),
        ("unknown", "unknown", 1),
    ]
    assert (
        "Eng (a1): m1 via p, 1 runs, tokens in/out/cached unknown/unknown/unknown"
        in trace.render_markdown(result)
    )


def test_missing_inputs_are_unknown() -> None:
    result = trace.build_trace({"issue": {}})
    assert result["task"] == {"id": "unknown", "title": "unknown"}
    assert result["agents"] == "unknown"
    assert result["reviews"] == {"rounds": "unknown", "verdicts": "unknown"}
    assert result["elapsed_seconds"] == "unknown"
    assert result["owner_relay_count"] == "unknown"
    assert result["billed_usd"]["usd"] is None
    text = trace.render_markdown(result)
    assert "verdicts: unknown" in text
    assert "Elapsed seconds: unknown" in text


def test_no_reported_cost_is_never_zero() -> None:
    runs: list[dict[str, object]] = [
        {"agentId": "a", "costUsd": None},
        {"costUsd": -1},
        {"costUsd": "x"},
    ]
    assert trace.reported_cost(runs) == {
        "usd": None,
        "runs_reporting": 0,
        "runs_total": 3,
    }
    assert trace.reported_cost([{"costUsd": True}])["usd"] is None


def test_empty_lists_are_measured_zero() -> None:
    result = trace.build_trace(
        {"issue": ISSUE, "runs": [], "comments": [], "reviews": []}
    )
    assert result["owner_relay_count"] == 0
    assert result["reviews"] == {"rounds": 0, "verdicts": []}
    assert result["agents"] == []


@pytest.mark.parametrize(
    "start", ["bad", None, "2026-01-01T00:00:00", "2026-01-01T02:00:00Z"]
)
def test_elapsed_unknown_for_bad_times(start: object) -> None:
    assert trace.elapsed_seconds({**ISSUE, "startedAt": start}) == "unknown"


def test_bundle_needs_issue() -> None:
    with pytest.raises(ValueError, match="issue"):
        trace.build_trace({})


def test_cli(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = tmp_path / "b.json"
    path.write_text(json.dumps({"issue": ISSUE, "runs": RUNS}), encoding="utf-8")
    trace.main([str(path), "--format", "json"])
    assert json.loads(capsys.readouterr().out)["task"]["id"] == "CAM-1"
    trace.main([str(path)])
    assert capsys.readouterr().out.startswith("# Trace: CAM-1 Demo")


@pytest.mark.parametrize(("content", "code"), [("{", 2), (None, 1), ("[]", 2)])
def test_cli_errors(tmp_path: Path, content: str | None, code: int) -> None:
    path = tmp_path / "b.json"
    if content is not None:
        path.write_text(content, encoding="utf-8")
    with pytest.raises(SystemExit) as exit_info:
        trace.main([str(path)])
    assert exit_info.value.code == code


def test_cli_bad_arguments() -> None:
    with pytest.raises(SystemExit) as exit_info:
        trace.main([])
    assert exit_info.value.code == 2


BAD_BUNDLES = [
    {"issue": {}, "runs": {}},
    {"issue": {}, "runs": [1]},
    {"issue": {}, "comments": "x"},
    {"issue": {}, "comments": ["x"]},
    {"issue": {}, "reviews": [[]]},
    {"issue": {}, "reviews": [{"user": "q", "state": "APPROVED"}]},
    {"issue": {}, "reviews": [{"state": ["APPROVED"]}]},
    {"issue": {}, "agent_names": {"a": 1}},
    {"issue": {}, "agent_names": []},
]


@pytest.mark.parametrize("bundle", BAD_BUNDLES)
def test_wrong_shape_is_invalid_bundle(
    tmp_path: Path, bundle: dict[str, object]
) -> None:
    with pytest.raises(ValueError, match="must"):
        trace.build_trace(bundle)
    path = tmp_path / "b.json"
    path.write_text(json.dumps(bundle), encoding="utf-8")
    with pytest.raises(SystemExit) as exit_info:
        trace.main([str(path)])
    assert exit_info.value.code == 2


@pytest.mark.parametrize("raw", ["1e400", "NaN", "Infinity", '"1e400"'])
def test_non_finite_cost_is_invalid_bundle(tmp_path: Path, raw: str) -> None:
    path = tmp_path / "b.json"
    path.write_text(
        '{"issue": {}, "runs": [{"costUsd": ' + raw + "}]}", encoding="utf-8"
    )
    with pytest.raises(SystemExit) as exit_info:
        trace.main([str(path)])
    assert exit_info.value.code == 2


def test_cost_total_overflow_is_invalid() -> None:
    runs = [{"costUsd": "1e308"}, {"costUsd": "1e308"}, {"costUsd": "1e308"}]
    with pytest.raises(ValueError, match="finite"):
        trace.build_trace({"issue": {}, "runs": runs})


def test_providers_are_not_conflated() -> None:
    def run(provider: str) -> dict[str, object]:
        return {"agentId": "a", "usageJson": {"model": "m", "provider": provider}}

    forward = trace.build_trace({"issue": {}, "runs": [run("p1"), run("p2")]})
    backward = trace.build_trace({"issue": {}, "runs": [run("p2"), run("p1")]})
    assert forward["agents"] == backward["agents"]
    assert [(a["provider"], a["runs"]) for a in forward["agents"]] == [
        ("p1", 1),
        ("p2", 1),
    ]


def test_markdown_title_newlines_are_flattened() -> None:
    result = trace.build_trace({"issue": {"identifier": "C-1", "title": "a\n- b\r\nc"}})
    heading = trace.render_markdown(result).split("\n")
    assert heading[0] == "# Trace: C-1 a - b c"
    assert heading[1] == ""


SUBSCRIPTION_RUN = {
    "agentId": "a",
    "costUsd": None,
    "usageJson": {
        "provider": "claude-subscription-directsdk-experimental",
        "model": "claude-sonnet-5-5",
        "costStatus": "unpriced",
        "billingType": "unknown",
        "inputTokens": 100,
        "outputTokens": 40,
        "cachedInputTokens": 60,
    },
}


def test_tokens_measured_but_billed_usd_stays_null() -> None:
    result = trace.build_trace(
        {"issue": {}, "runs": [SUBSCRIPTION_RUN, SUBSCRIPTION_RUN]}
    )
    assert result["measured_tokens"] == {
        "input": 200,
        "output": 80,
        "cached": 120,
        "runs_reporting": 2,
        "runs_total": 2,
    }
    assert result["billed_usd"]["usd"] is None
    assert result["agents"][0]["measured_tokens"] == {
        "input": 200,
        "output": 80,
        "cached": 120,
    }
    text = trace.render_markdown(result)
    assert "Measured tokens: input 200, output 80, cached 120 (2 of 2" in text
    assert "Billed USD: unknown (0 of 2" in text


def test_unmeasured_runs_are_not_zero() -> None:
    runs = [SUBSCRIPTION_RUN, {"agentId": "b", "usageJson": {}}, {"agentId": "c"}]
    result = trace.build_trace({"issue": {}, "runs": runs})
    assert result["measured_tokens"]["runs_reporting"] == 1
    assert result["measured_tokens"]["runs_total"] == 3
    empty = trace.measured_tokens([{"usageJson": None}])
    assert empty["input"] == empty["output"] == empty["cached"] == "unknown"
    assert trace.measured_tokens(None)["input"] == "unknown"


def test_token_columns_fallback_and_partial_counts() -> None:
    run = {"inputTokens": 5, "usageJson": {"outputTokens": 7, "cachedInputTokens": -1}}
    assert trace.run_tokens(run) == {"input": 5, "output": 7}
    assert (
        trace.run_tokens({"inputTokens": True, "usageJson": {"outputTokens": "9"}})
        is None
    )
    partial = trace.measured_tokens([run])
    assert partial["cached"] == "unknown"
