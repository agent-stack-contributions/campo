"""Quota-group cooldowns come from failed Paperclip runs (M3.2-R2)."""

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from control_plane.routing import availability as av

FIXTURE = Path(__file__).parent / "fixtures" / "routing" / "failed-runs.json"
REAL = {row["id"][:8]: row for row in json.loads(FIXTURE.read_text())}
CONFIG = {"default_minutes": 30, "max_hours": 168}
NOW = datetime(2026, 12, 9, 5, 0, tzinfo=UTC)


def at(hour: int, minute: int = 0, day: int = 9) -> datetime:
    return datetime(2026, 12, day, hour, minute, tzinfo=UTC)


def stamp(value: datetime) -> str:
    return value.isoformat().replace("+00:00", "Z")


def run(  # noqa: PLR0913
    agent: str,
    finished: datetime,
    *,
    status: str = "failed",
    error: str | None = None,
    code: str | None = "hermes_gateway_run_failed",
    started: datetime | None = None,
    ident: str | None = None,
) -> dict[str, Any]:
    return {
        "id": ident or f"{agent}-{finished.isoformat()}",
        "agentId": agent,
        "status": status,
        "errorCode": code if status == "failed" else None,
        "error": error if status == "failed" else None,
        "startedAt": stamp(started or finished - timedelta(seconds=20)),
        "finishedAt": stamp(finished),
        "createdAt": stamp(started or finished - timedelta(seconds=20)),
    }


LIMIT = "HTTP 429: Incomplete upstream response (status 429): resets 7:50am (UTC)"
BARE = "HTTP 429: Too many requests"


def test_the_six_real_failures_are_provider_limits():
    for ident in ("1470ae05", "3a061180", "12bdaaa4", "dba6a20a", "4c22a8af"):
        hit = av.classify(REAL[ident])
        assert hit is not None
        assert hit.kind == "provider-429"
        assert hit.reset is not None
    bare = av.classify(REAL["d27977ec"])
    assert bare is not None
    assert bare.reset is None


def test_real_reset_times_are_the_next_occurrence_after_the_failure():
    assert av.classify(REAL["1470ae05"]).reset == at(7, 50)  # type: ignore[union-attr]
    assert av.classify(REAL["12bdaaa4"]).reset == at(2, 50)  # type: ignore[union-attr]
    # Failed at 17:59 on the 8th: 9:20pm is the same day.
    assert av.classify(REAL["4c22a8af"]).reset == at(21, 20, day=8)  # type: ignore[union-attr]


@pytest.mark.parametrize("ident", ["0c525249", "ae5199f2", "90085aef", "84cfcc47"])
def test_other_real_failures_are_not_limits(ident):
    assert av.classify(REAL[ident]) is None


def test_a_paperclip_api_429_is_never_a_provider_limit():
    for text in (
        "HTTP 429: Too many requests PATCH /api/issues/abc",
        "Paperclip API returned 429 Too Many Requests",
    ):
        for code in (av.GATEWAY_FAILED, None):
            assert av.classify(run("a", at(4), error=text, code=code)) is None
    # A 429 from some other source without the gateway code is not taken either.
    assert av.classify(run("a", at(4), error=BARE, code=None)) is None
    assert av.classify(run("a", at(4), error=LIMIT, status="succeeded")) is None


def test_extra_usage_refusals_count_with_the_default_duration():
    text = "Claude plugin: extra usage is not enabled; ask the owner"
    hit = av.classify(run("a", at(4), error=text, code="adapter_failed"))
    assert hit == av.Hit("extra-usage", None)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("resets 7:50am (UTC)", at(7, 50)),
        ("resets 9pm (UTC)", at(21)),
        ("resets 12:00am (UTC)", at(0, day=10)),
        ("resets 12:30pm (GMT)", at(12, 30)),
        ("resets 6:00am (Europe/Paris)", at(5)),
        ("resets 3:00am (UTC)", at(3, day=10)),
        ("resets 7:50am", None),
        ("resets 7:50am (Mars/Olympus)", None),
        ("resets 13:50am (UTC)", None),
        ("no time here", None),
    ],
)
def test_reset_parsing(text, expected):
    assert av.parse_reset(text, at(4)) == expected


def test_backoff_doubles_and_clamps():
    assert av.backoff(1, CONFIG) == timedelta(minutes=30)
    assert av.backoff(3, CONFIG) == timedelta(minutes=120)
    assert av.backoff(30, CONFIG) == timedelta(hours=168)


def cooling(runs, now=NOW, mapping=None, config=CONFIG):
    return av.cooldowns(runs, mapping or {"a": "g", "b": "g", "c": "h"}, config, now)


def test_a_reset_time_sets_the_cooldown_for_the_whole_group():
    result = cooling([run("a", at(4, 18), error=LIMIT)])
    assert result["g"].until == at(7, 50)
    assert "h" not in result


def test_the_second_failure_in_a_group_does_not_extend_or_double_it():
    runs = [
        run("a", at(4, 18), error=BARE),
        run("b", at(4, 51), started=at(4, 17), error=BARE),
    ]
    result = cooling(runs)
    assert result["g"].hits == 1
    assert result["g"].until == at(4, 51) + timedelta(minutes=30)


def test_a_failure_after_the_cooldown_doubles_the_backoff():
    runs = [
        run("a", at(1), error=BARE),
        run("a", at(2), error=BARE),
        run("a", at(4), error=BARE),
    ]
    result = cooling(runs, now=at(4, 30))
    assert result["g"].hits == 3
    assert result["g"].until == at(4) + timedelta(minutes=120)


def test_a_cooldown_ends_by_itself_and_a_success_clears_the_streak():
    runs = [run("a", at(1), error=BARE)]
    assert cooling(runs, now=at(1, 29)) != {}
    assert cooling(runs, now=at(1, 31)) == {}
    ok = run("a", at(2), status="succeeded")
    again = run("a", at(3), error=BARE)
    assert cooling([*runs, ok, again], now=at(3, 10))["g"].hits == 1


def test_a_success_inside_the_cooldown_does_not_clear_it():
    runs = [
        run("a", at(4, 18), error=LIMIT),
        run("b", at(4, 40), status="succeeded", started=at(4, 10)),
    ]
    assert "g" in cooling(runs)


def test_a_success_after_the_reset_clears_it_even_if_now_is_earlier():
    runs = [
        run("a", at(4, 18), error=LIMIT),
        run("b", at(7, 55), status="succeeded"),
    ]
    assert cooling(runs, now=at(7, 56)) == {}


def test_the_reset_is_clamped_to_max_hours():
    config = {"default_minutes": 30, "max_hours": 1}
    result = cooling([run("a", at(4, 30), error=LIMIT)], config=config)
    assert result["g"].until == at(5, 30)


def test_runs_older_than_the_window_and_unmapped_agents_are_ignored():
    config = {"default_minutes": 30, "max_hours": 2}
    old = run("a", at(1), error=LIMIT)
    assert cooling([old], now=at(5), config=config) == {}
    assert cooling([run("zz", at(4, 50), error=LIMIT)]) == {}


def test_groups_follow_campo_model_through_the_catalog():
    agents: list[dict[str, Any]] = [
        {"id": "a", "metadata": {"campoModel": "m1"}},
        {"id": "b", "metadata": {"campoModel": "m2"}},
        {"id": "c", "metadata": {"campoModel": "unpooled"}},
        {"id": "d", "metadata": None},
    ]
    assert av.groups_of(agents, {"m1": "g", "m2": "g"}) == {"a": "g", "b": "g"}


def agent(ident, model="m1", status="idle", **extra):
    return {"id": ident, "status": status, "metadata": {"campoModel": model}, **extra}


def test_availability_marks_cooled_paused_and_unclassified_agents():
    cool = {"g": av.Cooldown("g", at(7, 50), "r", 1, "provider-429 until 07:50Z")}
    groups = {"m1": "g", "m2": "h"}
    agents = [
        agent("cooled"),
        agent("free", "m2"),
        agent("paused", "m2", status="paused"),
        agent("held", "m2", pausedAt="2026-12-09T00:00:00Z"),
        agent("gone", "m2", status="terminated"),
        agent("none", "unknown"),
    ]
    result = av.availability(agents, groups, cool, {}, lambda url: True)
    assert set(result) == {"cooled", "paused", "held", "gone", "none"}
    assert result["cooled"].until == at(7, 50)
    assert "quota group g" in result["cooled"].reason


def test_local_endpoints_are_probed_once_per_url_per_tick():
    calls: list[str] = []

    def probe(url: str) -> bool:
        calls.append(url)
        return False

    groups = {"l1": "x", "l2": "y"}
    local = {"l1": "http://h:1/v1", "l2": "http://h:1/v1"}
    agents = [agent("a", "l1"), agent("b", "l2"), agent("c", "l1")]
    result = av.availability(agents, groups, {}, local, probe)
    assert set(result) == {"a", "b", "c"}
    assert calls == ["http://h:1/v1"]
    assert "did not answer" in result["a"].reason
    up = av.availability(agents, groups, {}, local, lambda url: True)
    assert up == {}


def test_models_probe_reads_status_and_swallows_errors():
    class Reply:
        def __init__(self, status):
            self.status = status

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    seen: dict[str, Any] = {}

    def good(url, timeout):
        seen.update(url=url, timeout=timeout)
        return Reply(200)

    def down(url, timeout):
        raise OSError("refused")

    assert av.models_probe(opener=good)("http://h:1/v1/") is True
    assert seen == {"url": "http://h:1/v1/models", "timeout": 3.0}
    assert av.models_probe(opener=down)("http://h:1/v1") is False
    assert (
        av.models_probe(opener=lambda url, timeout: Reply(503))("http://h/v1") is False
    )
    assert av.models_probe(opener=good)("file:///etc") is False


def paged(rows):
    calls = []

    def fetch(offset, limit):
        calls.append(offset)
        return rows[offset : offset + limit]

    return fetch, calls


def many(count, newest=NOW):
    return [
        run("a", newest - timedelta(minutes=n), status="succeeded", ident=f"r{n}")
        for n in range(count)
    ]


def test_lookback_pages_until_a_short_page():
    fetch, calls = paged(many(250))
    rows, truncated = av.lookback(fetch, NOW, 168)
    assert len(rows) == 250
    assert truncated is False
    assert calls == [0, 100, 200]


def test_lookback_finds_a_failure_on_the_second_page():
    old = run("a", NOW - timedelta(hours=3), error=LIMIT, ident="old")
    rows = [*many(100), old, *many(40)[1:]]
    fetch, _ = paged(rows)
    got, _ = av.lookback(fetch, NOW, 168)
    assert any(row["id"] == "old" for row in got)
    assert "g" in cooling(got)


def test_lookback_stops_at_the_window_and_when_offset_is_ignored():
    day = timedelta(days=3)
    fetch, calls = paged(many(100, NOW - day) + many(100, NOW - 2 * day))
    _, _ = av.lookback(fetch, NOW, 24)
    assert calls == [0]
    page = many(100)
    rows, truncated = av.lookback(lambda offset, limit: page, NOW, 168)
    assert len(rows) == 100
    assert truncated is False


def test_lookback_reports_truncation_at_the_page_cap():
    endless = [
        run("a", NOW - timedelta(seconds=n), status="succeeded", ident=f"e{n}")
        for n in range(av.PAGE_SIZE * av.MAX_PAGES + 5)
    ]
    fetch, calls = paged(endless)
    rows, truncated = av.lookback(fetch, NOW, 168)
    assert truncated is True
    assert len(calls) == av.MAX_PAGES
    assert len(rows) == av.PAGE_SIZE * av.MAX_PAGES


def test_the_real_failures_cool_the_shared_account_once():
    # Architecture failed at 04:18 and Engineering at 04:51, same account.
    runs = [REAL["3a061180"], REAL["1470ae05"]]
    mapping = {
        REAL["3a061180"]["agentId"]: "claude",
        REAL["1470ae05"]["agentId"]: "claude",
    }
    result = av.cooldowns(runs, mapping, CONFIG, at(5))
    assert result["claude"].until == at(7, 50)
    assert av.cooldowns(runs, mapping, CONFIG, at(8)) == {}


def test_tool_guardrail_halt_does_not_cool_provider():
    error = "guardrail_halt: loop_web_search_cap (count=50)"
    assert av.classify(run("a", at(4), error=error)) is None
