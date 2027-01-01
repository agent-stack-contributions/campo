import json
from datetime import datetime, timedelta

import pytest

from control_plane.advisory import collect, identity, scorecard, telemetry, throughput

START = "2026-01-21T09:00:00Z"
END = "2026-01-21T10:00:00Z"
QUARTER = "2026-01-21T09:15:00Z"
URL = "https://example.org/repo/pulls/42"


def bundle(worker, team="A"):
    run = collect._run(
        {
            "agentId": worker,
            "status": "succeeded",
            "startedAt": START,
            "finishedAt": QUARTER,
            "contextSnapshot": {"wakeReason": "issue_monitor_due"},
        }
    )
    return {
        "issue": {"identifier": worker, "teamId": team},
        "runs": [run],
        "pull": {"merged_at": QUARTER, "html_url": URL},
    }


def teams(*items):
    return throughput.report(
        list(items), datetime.fromisoformat(START), datetime.fromisoformat(END)
    )["teams"]


def test_team_window(tmp_path, capsys):
    a, b = bundle("one"), bundle("two")
    b["runs"][0]["retryOfRunId"] = "earlier"
    a["runs"].append({"setupProbe": True, "status": "succeeded", "finishedAt": QUARTER})
    path = tmp_path / "sample.json"
    path.write_text(json.dumps([a, b]))
    args = [str(path), "--since", START, "--as-of", END]
    telemetry.main(args)
    text = capsys.readouterr().out
    assert "2 successful runs | mean 0.5, peak 2 workers | 45.0 idle min" in text
    assert text.count(URL) == 1
    telemetry.main([*args, "--format", "json"])
    row = json.loads(capsys.readouterr().out)["teams"][0]
    assert row["monitor_wakes"] == 2
    assert row["retries"] == row["linked_deliveries"] == 1
    assert row["idle_intervals"] == [
        [QUARTER.replace("Z", "+00:00"), END.replace("Z", "+00:00")]
    ]
    assert row["ready_without_worker_minutes"] is None


def test_clip_both_edges_union_wait_and_count_distinct_workers():
    a, b = bundle("a"), bundle("b", "B")
    first = a["runs"][0]
    first["startedAt"] = "2026-01-21T08:30:00Z"
    a["runs"].extend(
        [dict(first), dict(first, startedAt=QUARTER, finishedAt="2026-01-21T11:00:00Z")]
    )
    a["readyWithoutWorker"] = [
        {"start": first["startedAt"], "end": QUARTER},
        {"start": START, "end": QUARTER},
    ]
    b["runs"][0].pop("startedAt")
    b.pop("pull")
    x, y = teams(a, b)
    assert x["mean_workers"] == x["peak_workers"] == 1
    assert x["idle_minutes"] == 0
    assert x["ready_without_worker_minutes"] == 15
    assert y["mean_workers"] is y["linked_deliveries"] is None


def test_receipts_and_invalid_window():
    a = bundle("a")
    a["deliveries"] = [
        {"kind": "verified_release", "at": START, "url": URL + "/release"},
        {"kind": "published_decision", "at": QUARTER, "url": URL + "/decision"},
        {"kind": "merged_change", "at": END, "url": URL + "/late"},
    ]
    assert teams(a)[0]["linked_deliveries"] == 3
    with pytest.raises(ValueError, match="invalid window"):
        throughput.report(
            [a], datetime.fromisoformat(END), datetime.fromisoformat(START)
        )


def test_never_started_runs_do_not_hide_worker_time():
    item = bundle("a")
    item["runs"].extend(
        [
            {"status": "cancelled", "startedAt": None, "finishedAt": QUARTER},
            {"status": "scheduled_retry", "retryOfRunId": "old"},
        ]
    )
    row = teams(item)[0]
    assert row["mean_workers"] == 0.25
    assert row["peak_workers"] == 1
    assert row["idle_minutes"] == 45
    assert row["retries"] == 0
    item["runs"].append({"status": "running", "agentId": "b"})
    assert teams(item)[0]["mean_workers"] is None


def test_live_collection_groups_all_task_states_without_changing_scores(monkeypatch):
    from urllib.parse import parse_qs, urlsplit

    from control_plane.clients.paperclip import PaperclipClient

    states = ["done", "in_review", "blocked", "todo", "cancelled", "backlog"]

    def call(self, path):
        if "/issues?" in path:
            status = parse_qs(urlsplit(path).query)["status"][0]
            if status not in states:
                return []
            return [
                {
                    "id": status,
                    "identifier": status,
                    "status": status,
                    "projectId": "A" if status in states[:2] else "B",
                }
            ]
        if "/heartbeat-runs?" in path:
            return [
                dict(bundle(s)["runs"][0], id=s, issueId=s, finishedAt=END)
                for s in states
            ]
        return []

    monkeypatch.setattr(PaperclipClient, "call", call)
    settings = collect.LiveSettings("http://pc", "p", "co", "o/r", "http://fg", "f")
    items = collect.collect_bundles(collect.live_readers(settings))
    rows = {r["team"]: r for r in teams(*items)}
    assert rows["A"]["mean_workers"] == 2
    assert rows["B"]["mean_workers"] == 4
    original = [b for b in items if b["issue"]["status"] == "done"]
    end = datetime.fromisoformat(END)
    assert scorecard.aggregate(items, as_of=end) == scorecard.aggregate(
        original, as_of=end
    )
    observed = telemetry.aggregate(items, as_of=end)
    baseline = telemetry.aggregate(original, as_of=end)
    excluded = observed.pop("excluded_runs")
    baseline.pop("excluded_runs")
    assert excluded["activity_only"] == sum(
        len(b["runs"]) for b in items if b.get("throughputOnly")
    )
    assert observed == baseline
    assert identity.aggregate(items) == identity.aggregate(original)

    from dataclasses import replace

    def no_comments(*args):
        pytest.fail("runs-only export must not fetch comments")

    readers = replace(collect.live_readers(settings), list_comments=no_comments)
    activity = collect.collect_bundles(readers, runs_only=True)
    assert all(item["throughputOnly"] for item in activity)
    assert teams(*activity) == teams(*items)


def test_runs_only_cannot_publish_scores():
    argv = [
        "--paperclip-url http://pc --company-id co --git-url http://fg",
        "--runs-only --out bundles.json --publish-scores scores",
    ]
    with pytest.raises(SystemExit) as exc:
        collect.main(" ".join(argv).split())
    assert exc.value.code == 2


@pytest.mark.parametrize("paged", [True, False])
def test_collected_history_before_newest_page(monkeypatch, paged):
    from urllib.parse import parse_qs, urlsplit

    from control_plane.clients.paperclip import PaperclipClient

    start = datetime.fromisoformat(START)

    def stamp(i):
        return (start + timedelta(minutes=i)).isoformat()

    runs = [
        {
            "id": str(i),
            "issueId": "one",
            "agentId": "worker",
            "status": "succeeded",
            "createdAt": stamp(i),
            "startedAt": stamp(i),
            "finishedAt": stamp(i + 1),
        }
        for i in reversed(range(-1, 1499))
    ]

    # The long run is older than the newest page but spans the later hour.
    runs.append(
        dict(
            runs[-1],
            id="long",
            issueId="two",
            agentId="other",
            createdAt=stamp(-2),
            startedAt=stamp(-2),
            finishedAt=stamp(600),
        )
    )

    def call(self, path):
        if "/issues?status=done&" in path:
            return [
                {"id": "one", "identifier": "one", "status": "done", "projectId": "A"},
                {"id": "two", "identifier": "two", "status": "done", "projectId": "B"},
            ]
        if "/heartbeat-runs?" in path:
            offset = int(parse_qs(urlsplit(path).query)["offset"][0]) if paged else 0
            return runs[offset : offset + 1000]
        return []

    monkeypatch.setattr(PaperclipClient, "call", call)
    settings = collect.LiveSettings("http://pc", "p", "co", "o/r", "http://fg", "f")
    items = json.loads(
        json.dumps(collect.collect_bundles(collect.live_readers(settings)))
    )
    row = teams(*items)[0]
    if paged:
        assert row["successful_runs"] == 60
        assert row["mean_workers"] == 1
        assert row["idle_minutes"] == 0
    else:
        assert items[0]["runHistorySince"] == stamp(499)
        for key in (
            "successful_runs",
            "mean_workers",
            "peak_workers",
            "idle_minutes",
            "idle_intervals",
            "monitor_wakes",
            "external_job_wakes",
            "changed_monitor_results",
            "unchanged_monitor_polls",
            "retries",
        ):
            assert row[key] is None
        recent = throughput.report(
            items,
            datetime.fromisoformat(stamp(500)),
            datetime.fromisoformat(stamp(560)),
        )
        assert recent["teams"][0]["successful_runs"] is None

    export = collect.collect_bundles(collect.live_readers(settings), runs_only=True)
    later = throughput.report(
        export, datetime.fromisoformat(stamp(500)), datetime.fromisoformat(stamp(560))
    )
    busy = next(team for team in later["teams"] if team["team"] == "B")
    if paged:
        assert busy["mean_workers"] == 1
        assert busy["idle_minutes"] == 0
    else:
        for key in (
            "successful_runs",
            "mean_workers",
            "peak_workers",
            "idle_minutes",
            "idle_intervals",
        ):
            assert busy[key] is None
        assert (
            "unknown successful runs | mean unknown, peak unknown workers | unknown idle min"
            in throughput.render(later)
        )


def test_run_keeps_context_snapshot_wake_reason_when_top_level_is_empty():
    null_top = collect._run(
        {
            "agentId": "w1",
            "status": "succeeded",
            "wakeReason": None,
            "contextSnapshot": {"wakeReason": "setup_probe"},
        }
    )
    assert null_top["wakeReason"] == "setup_probe"
    empty_top = collect._run(
        {
            "agentId": "w1",
            "status": "succeeded",
            "wakeReason": "",
            "contextSnapshot": {"wakeReason": "issue_monitor_due"},
        }
    )
    assert empty_top["wakeReason"] == "issue_monitor_due"
    explicit_top = collect._run(
        {
            "agentId": "w1",
            "status": "succeeded",
            "wakeReason": "manual",
            "contextSnapshot": {"wakeReason": "issue_monitor_due"},
        }
    )
    assert explicit_top["wakeReason"] == "manual"


def test_monitor_polls_extraction_and_window_counts():
    from control_plane.advisory import paperclip_evidence

    activity = [
        {
            "id": "a-dup",
            "action": "issue.monitor_poll_recorded",
            "createdAt": "2026-01-21T09:10:00Z",
            "details": {"changed": False},
        },
        {
            "id": "a-dup",
            "action": "issue.monitor_poll_recorded",
            "createdAt": "2026-01-21T09:10:00Z",
            "details": {"changed": False},
        },
        {
            "id": "a-2",
            "action": "issue.external_job_completed",
            "createdAt": "2026-01-21T09:20:00Z",
            "details": {"changed": True},
        },
        {
            "id": "a-late",
            "action": "issue.monitor_poll_recorded",
            "createdAt": END,
            "details": {"changed": False},
        },
        {
            "id": "a-bad",
            "action": "issue.monitor_poll_recorded",
            "createdAt": "2026-01-21T09:25:00Z",
            "details": {"changed": "yes"},
        },
    ]
    polls = paperclip_evidence.monitor_polls(activity)
    assert polls == [
        {
            "at": "2026-01-21T09:10:00Z",
            "changed": False,
            "action": "issue.monitor_poll_recorded",
        },
        {
            "at": "2026-01-21T09:20:00Z",
            "changed": True,
            "action": "issue.external_job_completed",
        },
        {
            "at": END,
            "changed": False,
            "action": "issue.monitor_poll_recorded",
        },
    ]
    item = bundle("w1")
    item["monitorPolls"] = polls
    item["runs"].append(
        collect._run(
            {
                "agentId": "w1",
                "status": "succeeded",
                "startedAt": "2026-01-21T09:20:00Z",
                "finishedAt": "2026-01-21T09:22:00Z",
                "contextSnapshot": {"wakeReason": "external_job_completed"},
            }
        )
    )
    row = teams(item)[0]
    assert row["external_job_wakes"] == 1
    assert row["changed_monitor_results"] == 1
    assert row["unchanged_monitor_polls"] == 1
    rendered = throughput.render(
        throughput.report(
            [item], datetime.fromisoformat(START), datetime.fromisoformat(END)
        )
    )
    assert "1 external job wakes (1 changed, 1 unchanged)" in rendered


def test_monitor_poll_fallback_from_runs_only_and_shared_account_wiring():
    # Fallback without monitorPolls defaults external_job_completed to changed unless
    # explicitly false, and leaves issue_monitor_due uncounted without a boolean flag.
    item = {
        "issue": {"identifier": "i-fb", "teamId": "A"},
        "runs": [
            collect._run(
                {
                    "agentId": "w1",
                    "status": "succeeded",
                    "startedAt": START,
                    "finishedAt": QUARTER,
                    "contextSnapshot": {"wakeReason": "external_job_completed"},
                }
            ),
            collect._run(
                {
                    "agentId": "w1",
                    "status": "succeeded",
                    "startedAt": START,
                    "finishedAt": QUARTER,
                    "contextSnapshot": {
                        "wakeReason": "external_job_completed",
                        "changed": False,
                    },
                }
            ),
            collect._run(
                {
                    "agentId": "w1",
                    "status": "succeeded",
                    "startedAt": START,
                    "finishedAt": QUARTER,
                    "contextSnapshot": {
                        "wakeReason": "issue_monitor_due",
                        "changed": True,
                    },
                }
            ),
            collect._run(
                {
                    "agentId": "w1",
                    "status": "succeeded",
                    "startedAt": START,
                    "finishedAt": QUARTER,
                    "contextSnapshot": {
                        "wakeReason": "issue_monitor_due",
                        "changed": False,
                    },
                }
            ),
            collect._run(
                {
                    "agentId": "w1",
                    "status": "succeeded",
                    "startedAt": START,
                    "finishedAt": QUARTER,
                    "contextSnapshot": {"wakeReason": "issue_monitor_due"},
                }
            ),
        ],
    }
    row = teams(item)[0]
    assert row["monitor_wakes"] == 3
    assert row["external_job_wakes"] == 2
    assert row["changed_monitor_results"] == 2
    assert row["unchanged_monitor_polls"] == 2

    # SharedAccountReaders attaches monitorPolls when activity contains poll events.
    activity = [
        {
            "id": "ev-1",
            "action": "issue.monitor_poll_recorded",
            "createdAt": QUARTER,
            "details": {"changed": False},
        }
    ]
    from control_plane.advisory.readers import SharedAccountReaders

    readers = SharedAccountReaders(
        list_issues=lambda page, _limit: (
            [{"id": "i-1", "identifier": "i-1", "status": "done"}] if page == 1 else []
        ),
        list_agents=lambda _page, _limit: [],
        list_runs=lambda _page, _limit: [],
        list_comments=lambda _iid, page, _limit: (
            [{"body": "Opened PR #7", "created_at": START}] if page == 1 else []
        ),
        get_pull=lambda _n: {
            "number": 7,
            "user": {"login": "bot"},
            "head": {"sha": "h"},
            "base": {"sha": "b"},
        },
        list_reviews=lambda _n, _p, _l: [],
        get_status=lambda _sha: {},
        list_products=lambda _iid: [],
        list_activity=lambda _iid: activity,
        repo="o/r",
    )
    bundles = collect.collect_bundles(readers)
    assert bundles[0]["monitorPolls"] == [
        {
            "at": QUARTER,
            "changed": False,
            "action": "issue.monitor_poll_recorded",
        }
    ]
