"""Account readings change order, never eligibility or existing assignments."""

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest

from control_plane.delivery import reconcile
from control_plane.routing import config, readings, router
from tests.test_routing_router import (
    NOW,
    ROUTING,
    Desk,
    agent,
    limit_run,
    stamp,
    ticket,
)

TEAM = [agent(k, "standard", k) for k in "abc"]
RULES = readings.settings(
    {
        "windows": {
            "short": {"length_minutes": 300, "max_age_minutes": 60},
            "weekly": {"length_minutes": 10080, "max_age_minutes": 1440},
        },
        "unlimited_groups": ["qg-c"],
    },
    {"qg-a", "qg-b", "qg-c"},
)
ROUTE: readings.Row = {**ROUTING, "allowance": RULES}


def put(root, model, value, window="short", *, age=0, left=240):  # noqa: PLR0913 -- reading and clock
    row = {
        "group": "qg-" + model,
        "window": window,
        "remaining": value,
        "resets_at": stamp(NOW + timedelta(minutes=left)),
        "observed_at": stamp(NOW - timedelta(minutes=age)),
        "source": "manual",
    }
    readings.update(root / readings.FILE, (row["group"], window), row, ROUTE, NOW)


def run(root, desk, minutes=0, review="qa", routing=ROUTE):
    path = config.stage(root, routing)
    desk.clock = NOW + timedelta(minutes=minutes)
    router.run(
        desk,
        router.Place("co", "lead"),
        routing,
        desk.clock,
        routing_path=path,
        reviewer_pool=review,
    )
    return desk.writes


def assignments(writes):
    """The assignee writes, excluding durable recovery comments."""
    return [write for write in writes if write[0] == "PATCH"]


def routing_notes(writes):
    """The final routing explanations, excluding intent and abort markers."""
    return [
        write
        for write in writes
        if write[0] == "COMMENT" and "<!-- campo:routing:" in write[2]["body"]
    ]


def test_overflow_and_upgrade(tmp_path):
    put(tmp_path, "a", 10, age=1)
    put(tmp_path, "b", 80)
    desk = Desk(TEAM[:2], [ticket(), ticket("CAM-2")])
    writes = run(tmp_path, desk)
    assert assignments(writes) == [
        ("PATCH", "issue-CAM-1", {"assigneeAgentId": "id-b"}),
        ("PATCH", "issue-CAM-2", {"assigneeAgentId": "id-a"}),
    ]
    notes = routing_notes(writes)
    assert [w[:2] for w in notes] == [
        ("COMMENT", "issue-CAM-1"),
        ("COMMENT", "issue-CAM-2"),
    ]
    assert "constrained: qg-a" in notes[0][2]["body"]
    assert "over_max_open" in notes[1][2]["body"]
    put(tmp_path, "a", 90)
    before = list(desk.writes)
    run(tmp_path, desk, 1)
    assert desk.writes == before
    assert assignments(run(tmp_path, Desk(TEAM[:2], [ticket()]), 1))[0][2] == {
        "assigneeAgentId": "id-a"
    }


def test_expiry_and_stability(tmp_path):
    put(tmp_path, "a", 1, left=30)
    put(tmp_path, "b", 80)
    for minutes in (0, 20):
        writes = run(tmp_path, Desk(TEAM[:2], [ticket()]), minutes)
        assert assignments(writes)[0][2] == {"assigneeAgentId": "id-b"}
        assert "short 0.10" in routing_notes(writes)[0][2]["body"]
    writes = run(tmp_path, Desk(TEAM[:2], [ticket()]), 31)
    assert assignments(writes)[0][2] == {"assigneeAgentId": "id-a"}
    assert "expired" in routing_notes(writes)[0][2]["body"]


@pytest.mark.parametrize("expired", ["weekly", "short"])
def test_window_mismatch(tmp_path, expired):
    for window in ("short", "weekly"):
        put(tmp_path, "a", 1, window, left=5 if window == expired else 200)
        put(tmp_path, "b", 80, window)
    assert (
        "different windows"
        in routing_notes(run(tmp_path, Desk(TEAM[:2], [ticket()]), 6))[0][2]["body"]
    )


def test_review_unlimited_and_disabled(tmp_path):
    baseline = run(tmp_path, Desk(TEAM[:2], [ticket()]), routing=ROUTING)
    put(tmp_path, "a", 1)
    put(tmp_path, "b", 2)
    assert run(tmp_path, Desk(TEAM[:2], [ticket()]), routing=ROUTING) == baseline
    assert assignments(run(tmp_path, Desk(TEAM, [ticket()])))[0][2] == {
        "assigneeAgentId": "id-c"
    }
    assert assignments(run(tmp_path, Desk(TEAM[:2], [ticket()])))[0][2] == {
        "assigneeAgentId": "id-a"
    }
    assert (
        "reviewer pool"
        in routing_notes(run(tmp_path, Desk(TEAM, [ticket()]), review="engineer"))[0][
            2
        ]["body"]
    )


def test_failure_after_reading(tmp_path):
    put(tmp_path, "a", 1, "weekly", age=40, left=500)
    put(tmp_path, "b", 80, "weekly", left=500)
    desk = Desk(TEAM[:2], [ticket()], [limit_run("id-a")])
    assert "before limit failure" in run(tmp_path, desk, 180)[-1][2]["body"]


def test_bad_file(tmp_path):
    path = tmp_path / readings.FILE
    for reason in ("missing readings", "corrupt readings", "unreadable readings"):
        writes = run(tmp_path, Desk(TEAM[:2], [ticket()]))
        assert reason in routing_notes(writes)[0][2]["body"]
        if not path.exists():
            path.write_text("{")
        elif path.is_file():
            path.unlink()
            path.mkdir()


@pytest.mark.parametrize(
    "args",
    [
        ("x", 1),
        ("a", -1),
        ("a", 101),
        ("a", float("nan")),
        ("a", float("inf")),
        ("a", 10, "model"),
    ],
)
def test_invalid(tmp_path, args):
    with pytest.raises(ValueError, match=r"unknown|remaining"):
        put(tmp_path, *args)


@pytest.mark.parametrize("opts", [{"age": -1}, {"left": -1}, {"left": 301}])
def test_invalid_times(tmp_path, opts):
    with pytest.raises(ValueError, match=r"reset|future"):
        put(tmp_path, "a", 10, **opts)


def test_concurrent(tmp_path):
    with ThreadPoolExecutor(2) as workers:
        list(workers.map(lambda model: put(tmp_path, model, 20, left=5), "ab"))
    path = tmp_path / readings.FILE
    assert path.stat().st_mode & 0o777 == 0o600
    assert len(readings.load(path, ROUTE, NOW)) == 2
    assert (
        "constrained: none"
        in routing_notes(run(tmp_path, Desk(TEAM[:2], [ticket()])))[0][2]["body"]
    )


def test_prefers_until_full(tmp_path):
    route = deepcopy(ROUTE)
    route["pools"]["engineer"]["max_open"]["standard"] = 2
    put(tmp_path, "a", 20)
    put(tmp_path, "b", 80)
    desk = Desk(TEAM[:2], [ticket(f"CAM-{i}") for i in range(3)])
    writes = run(tmp_path, desk, routing=route)
    assert [w[2]["assigneeAgentId"] for w in assignments(writes)] == [
        "id-b",
        "id-b",
        "id-a",
    ]
    before = list(desk.writes)
    run(tmp_path, desk, 5, routing=route)
    assert desk.writes == before


def test_stale_short_disables_fresh_weekly(tmp_path):
    for key in "ab":
        put(tmp_path, key, 10 if key == "a" else 80, "weekly")
        put(tmp_path, key, 20)
    writes = run(tmp_path, Desk(TEAM[:2], [ticket()]), 61)
    assert "stale" in routing_notes(writes)[0][2]["body"]
    assert assignments(writes)[0][2] == {"assigneeAgentId": "id-a"}


@pytest.mark.parametrize("change", ["remove", "shorten", "move"])
def test_restaged_settings(tmp_path, change):
    route = deepcopy(ROUTE)
    windows = route["allowance"]["windows"]
    put(tmp_path, "a", 1, left=100)
    put(tmp_path, "b", 80, left=100)
    if change == "remove":
        put(tmp_path, "a", 50, "weekly")
        del windows["weekly"]
    elif change == "shorten":
        put(tmp_path, "c", 50)
        windows["short"]["length_minutes"] = 200
    else:
        put(tmp_path, "c", 50)
        route["groups"]["c"] = "qg-b"
        route["allowance"]["unlimited_groups"] = []
    writes = run(tmp_path, Desk(TEAM[:2], [ticket()]), routing=route)
    assert assignments(writes)[0][2] == {"assigneeAgentId": "id-b"}
    path = tmp_path / readings.FILE
    key = ("qg-a", "short")
    data = readings.load(path, route, NOW)
    assert set(data) == {key, ("qg-b", "short")}
    readings.update(path, key, None, route, NOW)
    readings.update(path, key, data[key], route, NOW)
    assert readings.load(path, route, NOW) == data


@pytest.mark.parametrize(("review", "expected"), [("qa", "id-b"), ("engineer", "id-a")])
def test_delivery_route_phase(tmp_path, review, expected):
    path = config.stage(tmp_path, ROUTE)
    put(tmp_path, "a", 1)
    put(tmp_path, "b", 80)
    desk = Desk(TEAM[:2], [ticket()])
    target = reconcile.Target("org/repo", "co", "project", review, "lead")
    with patch.object(router, "datetime") as clock:
        clock.now.return_value = NOW
        result = reconcile.route_phase(desk, target, str(path))
    assert "routing" not in result, result
    assert assignments(desk.writes)[0][2] == {"assigneeAgentId": expected}
    reason = "reviewer pool" if review == "engineer" else "constrained: qg-a"
    assert reason in routing_notes(desk.writes)[0][2]["body"]


def test_terminated_identity_does_not_replace_live_group(tmp_path):
    put(tmp_path, "a", 1)
    put(tmp_path, "b", 80)
    old = agent("a", "standard", "b", id="old", lifecycleState="terminated")
    writes = run(tmp_path, Desk([*TEAM[:2], old], [ticket()]))
    assert assignments(writes)[0][2] == {"assigneeAgentId": "id-b"}


def test_unlimited_peer_constrains_below_pace_above_reserve(tmp_path):
    # remaining=50 with 240/300 min left => pace 0.625 (< 1.0), above 15% reserve.
    put(tmp_path, "a", 50, left=240)
    writes = run(tmp_path, Desk([TEAM[0], TEAM[2]], [ticket()]))
    assert assignments(writes)[0][2] == {"assigneeAgentId": "id-c"}
    assert "constrained: qg-a" in routing_notes(writes)[0][2]["body"]


def test_unlimited_peer_allows_ahead_of_pace_limited_peer(tmp_path):
    # remaining=90 with 240/300 min left => pace 1.125 (>= 1.0).
    put(tmp_path, "a", 90, left=240)
    writes = run(tmp_path, Desk([TEAM[0], TEAM[2]], [ticket()]))
    assert assignments(writes)[0][2] == {"assigneeAgentId": "id-a"}
    assert "constrained: none" in routing_notes(writes)[0][2]["body"]


def _cli(monkeypatch, argv):
    monkeypatch.setattr("sys.argv", ["readings", *argv])
    readings.main()


def test_readings_cli_list_set_and_clear(tmp_path, monkeypatch, capsys):
    path = config.stage(tmp_path, ROUTE)
    assert path is not None
    data_path = path.with_name(readings.FILE)
    now = datetime.now(UTC)
    reset = (now + timedelta(minutes=240)).isoformat()
    observed = (now - timedelta(minutes=10)).isoformat()

    _cli(monkeypatch, ["--routing", str(path), "list"])
    assert capsys.readouterr().out.splitlines() == [
        "qg-a a",
        "qg-b b",
        "qg-c c",
    ]

    _cli(
        monkeypatch,
        [
            "--routing",
            str(path),
            "set",
            "qg-a",
            "short",
            "40",
            reset,
            "--observed-at",
            observed,
        ],
    )
    loaded = readings.load(data_path, ROUTE, now)
    assert loaded[("qg-a", "short")]["observed_at"] == observed
    assert loaded[("qg-a", "short")]["remaining"] == 40.0
    assert data_path.stat().st_mode & 0o777 == 0o600

    # Without --observed-at, readings.main stamps current UTC time.
    _cli(monkeypatch, ["--routing", str(path), "set", "qg-b", "short", "70", reset])
    loaded = readings.load(data_path, ROUTE, datetime.now(UTC))
    assert ("qg-b", "short") in loaded
    assert loaded[("qg-b", "short")]["source"] == "manual"

    _cli(monkeypatch, ["--routing", str(path), "clear", "qg-a", "short"])
    loaded = readings.load(data_path, ROUTE, datetime.now(UTC))
    assert set(loaded) == {("qg-b", "short")}


@pytest.mark.parametrize(
    "case",
    [
        (ROUTING, ["clear", "qg-a", "short"], "enable routing.allowance first"),
        (ROUTE, ["set", "qg-x", "short", "50"], "unknown group"),
        (ROUTE, ["set", "qg-a", "short", "101"], "remaining must be between 0 and 100"),
        (
            ROUTE,
            ["set", "qg-a", "short", "50"],
            "future observation or reset before observation",
        ),
        (
            ROUTE,
            ["set", "qg-a", "short", "50", "--observed-at"],
            "reset must be in the future",
        ),
    ],
)
def test_readings_cli_errors(tmp_path, monkeypatch, capsys, case):
    routing, extra, match = case
    path = config.stage(tmp_path, routing)
    if extra[0] == "set":
        now = datetime.now(UTC)
        delta = -10 if "future" in match else 240
        reset = (now + timedelta(minutes=delta)).isoformat()
        if extra[-1] == "--observed-at":
            extra = [
                *extra[:-1],
                reset,
                "--observed-at",
                (now - timedelta(minutes=20)).isoformat(),
            ]
        else:
            extra = [*extra, reset]
    with pytest.raises(SystemExit) as exc:
        _cli(monkeypatch, ["--routing", str(path), *extra])
    assert exc.value.code == 2
    assert match in capsys.readouterr().err


def test_readings_cli_invalid_window_and_missing_file(tmp_path, monkeypatch, capsys):
    path = config.stage(tmp_path, ROUTE)
    with pytest.raises(SystemExit) as exc:
        _cli(monkeypatch, ["--routing", str(path), "clear", "qg-a", "model"])
    assert exc.value.code == 2
    assert "invalid choice" in capsys.readouterr().err

    missing = tmp_path / "missing.json"
    with pytest.raises(SystemExit) as exc:
        _cli(monkeypatch, ["--routing", str(missing), "list"])
    assert exc.value.code == 2
    assert "missing.json" in capsys.readouterr().err


def test_readings_cli_rejects_naive_timestamp(tmp_path, monkeypatch, capsys):
    path = config.stage(tmp_path, ROUTE)
    naive = (
        (datetime.now(UTC) + timedelta(minutes=120)).replace(tzinfo=None).isoformat()
    )
    with pytest.raises(SystemExit) as exc:
        _cli(monkeypatch, ["--routing", str(path), "set", "qg-a", "short", "50", naive])
    assert exc.value.code == 2
    assert "include the time zone" in capsys.readouterr().err
