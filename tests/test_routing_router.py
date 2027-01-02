"""The router phase assigns pooled tickets and never loops (M3.2-R4)."""

import json
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest

from control_plane.delivery import reconcile
from control_plane.routing import config as routing_config
from control_plane.routing import router
from control_plane.sandbox import delivery

NOW = datetime(2026, 12, 9, 5, 0, tzinfo=UTC)
LIMIT = "HTTP 429: Incomplete upstream response (status 429): resets 7:50am (UTC)"
LEAD = "lead-agent"
ROUTING = {
    "enabled": True,
    "pools": {
        "engineer": {
            "models": ["a", "b", "c"],
            "default_tier": "standard",
            "max_open": {"junior": 1, "standard": 1, "senior": 2},
        }
    },
    "cooldown": {"default_minutes": 30, "max_hours": 168},
    "escalate_after_hours": 4,
    "groups": {"a": "qg-a", "b": "qg-b", "c": "qg-c"},
    "local": {},
}


def stamp(value: datetime) -> str:
    return value.isoformat().replace("+00:00", "Z")


def agent(ident: str, seniority: str, model: str, **extra: Any) -> dict[str, Any]:
    return {
        "id": f"id-{ident}",
        "status": "idle",
        "pausedAt": None,
        "lifecycleState": "active",
        "metadata": {
            "campoIdentity": ident,
            "campoRole": "engineer",
            "campoSeniority": seniority,
            "campoModel": model,
        },
        **extra,
    }


class Desk:
    """A Paperclip double that records every write."""

    def __init__(self, agents, issues, runs=()):
        self.agents = agents
        self.issues = {i["id"]: i for i in issues}
        self.comments: dict[str, list[dict[str, Any]]] = {}
        self.runs = list(runs)
        self.writes: list[tuple[str, str, dict[str, Any]]] = []
        self.clock = NOW

    def __call__(self, path, body=None, method=None):
        url = urlsplit(path)
        query = {k: v[0] for k, v in parse_qs(url.query).items()}
        parts = url.path.split("/")
        if url.path.endswith("/agents"):
            return self.agents
        if url.path.endswith("/heartbeat-runs"):
            offset, limit = int(query["offset"]), int(query["limit"])
            return self.runs[offset : offset + limit]
        if url.path.endswith("/issues"):
            wanted = set(query["status"].split(","))
            rows = [i for i in self.issues.values() if i["status"] in wanted]
            offset, limit = int(query["offset"]), int(query["limit"])
            # Like Paperclip, a list row names its blockers only on request.
            if query.get("includeBlockedBy") != "true":
                rows = [
                    {k: v for k, v in row.items() if k != "blockedBy"} for row in rows
                ]
            return rows[offset : offset + limit]
        if parts[-1] == "comments":
            return self.comment(parts[-2], body)
        issue = self.issues[parts[-1]]
        if method == "PATCH":
            self.writes.append(("PATCH", issue["id"], body))
            issue.update(body)
        return issue

    def comment(self, issue, body):
        if body is None:
            return self.comments.get(issue, [])
        self.writes.append(("COMMENT", issue, body))
        row = {"body": body["body"], "createdAt": stamp(self.clock)}
        self.comments.setdefault(issue, []).append(row)
        return row


def ticket(ident="CAM-1", labels=("pool:engineer",), **extra):
    return {
        "id": f"issue-{ident}",
        "identifier": ident,
        "status": "todo",
        "assigneeAgentId": None,
        "assigneeUserId": None,
        "labels": [{"name": name} for name in labels],
        "createdAt": stamp(NOW - timedelta(hours=1)),
        **extra,
    }


def limit_run(who: str, ident: str = "r1") -> dict[str, Any]:
    done = NOW - timedelta(minutes=30)
    return {
        "id": ident,
        "agentId": who,
        "status": "failed",
        "errorCode": "hermes_gateway_run_failed",
        "error": LIMIT,
        "startedAt": stamp(done - timedelta(seconds=9)),
        "finishedAt": stamp(done),
        "createdAt": stamp(done - timedelta(seconds=9)),
    }


TEAM = [
    agent("tarik", "standard", "a"),
    agent("nia", "senior", "b"),
    agent("jun", "junior", "c"),
]


def go(desk, now=NOW, routing=ROUTING, lead=LEAD):
    desk.clock = now
    return router.run(desk, router.Place("co", lead), routing, now)


def test_an_unassigned_ticket_goes_to_the_lowest_sufficient_member_and_says_why():
    desk = Desk(TEAM, [ticket()])
    assert go(desk) == {"routing:CAM-1": "routed to tarik"}
    patch = [w for w in desk.writes if w[0] == "PATCH"]
    assert patch == [("PATCH", "issue-CAM-1", {"assigneeAgentId": "id-tarik"})]
    note = desk.comments["issue-CAM-1"][-1]["body"]
    assert "<!-- campo:routing:CAM-1:tarik:1 -->" in note
    assert "jun: below_tier" in note


def test_a_second_tick_writes_nothing():
    desk = Desk(TEAM, [ticket()])
    go(desk)
    before = list(desk.writes)
    assert go(desk) == {}
    assert desk.writes == before


def test_a_cooled_quota_group_is_skipped_and_named():
    desk = Desk(TEAM, [ticket()], [limit_run("id-tarik")])
    assert go(desk) == {"routing:CAM-1": "routed to nia"}
    assert "tarik: quota group qg-a" in desk.comments["issue-CAM-1"][-1]["body"]


def test_a_ticket_without_a_pool_label_is_never_touched():
    desk = Desk(TEAM, [ticket(labels=("tier:senior",))])
    assert go(desk) == {}
    assert desk.writes == []


def test_a_tier_label_raises_the_minimum_seniority():
    desk = Desk(TEAM, [ticket(labels=("pool:engineer", "tier:senior"))])
    assert go(desk) == {"routing:CAM-1": "routed to nia"}


def test_two_pool_labels_are_ambiguous_and_left_unrouted():
    desk = Desk(TEAM, [ticket(labels=("pool:engineer", "pool:qa"))])
    assert go(desk) == {"routing:CAM-1": "ambiguous-pool"}
    assert desk.writes == []


def test_max_open_counts_assigned_work_and_spreads_one_tick():
    desk = Desk(TEAM, [ticket("CAM-1"), ticket("CAM-2")])
    assert go(desk) == {
        "routing:CAM-1": "routed to tarik",
        "routing:CAM-2": "routed to nia",
    }


FAST = {**ROUTING, "escalate_after_hours": 1}


def test_nobody_available_waits_once_then_escalates_once_and_stops():
    desk = Desk([TEAM[0]], [ticket()], [limit_run("id-tarik")])
    assert go(desk, routing=FAST) == {"routing:CAM-1": "waiting"}
    later = NOW + timedelta(minutes=30)
    assert go(desk, later, FAST) == {"routing:CAM-1": "waiting"}
    assert len(desk.comments["issue-CAM-1"]) == 1
    assert "no available member" in desk.comments["issue-CAM-1"][-1]["body"]
    assert go(desk, NOW + timedelta(minutes=90), FAST) == {"routing:CAM-1": "escalated"}
    assert desk.issues["issue-CAM-1"]["assigneeAgentId"] == LEAD
    writes = len(desk.writes)
    assert go(desk, NOW + timedelta(hours=2), FAST) == {}
    assert len(desk.writes) == writes


def test_escalation_needs_a_lead():
    desk = Desk([TEAM[0]], [ticket()], [limit_run("id-tarik")])
    go(desk, routing=FAST, lead="")
    done = go(desk, NOW + timedelta(minutes=90), FAST, lead="")
    assert done == {"routing:CAM-1": "waiting"}
    assert desk.issues["issue-CAM-1"]["assigneeAgentId"] is None


def test_a_router_owned_todo_ticket_moves_away_from_a_cooled_member():
    desk = Desk(TEAM, [ticket()])
    go(desk)
    desk.runs = [limit_run("id-tarik")]
    assert go(desk) == {"routing:CAM-1": "routed to nia"}
    assert (
        "<!-- campo:routing:CAM-1:nia:2 -->" in desk.comments["issue-CAM-1"][-1]["body"]
    )
    assert go(desk) == {}


def test_a_ticket_the_lead_reassigned_after_the_marker_is_left_alone():
    desk = Desk(TEAM, [ticket()])
    go(desk)
    desk.issues["issue-CAM-1"]["assigneeAgentId"] = "id-nia"
    desk.runs = [limit_run("id-nia")]
    writes = len(desk.writes)
    assert go(desk) == {}
    assert len(desk.writes) == writes


def test_a_direct_assignment_without_a_marker_is_left_alone():
    desk = Desk(TEAM, [ticket(assigneeAgentId="id-tarik")], [limit_run("id-tarik")])
    assert go(desk) == {}
    assert desk.writes == []


def test_a_started_ticket_is_never_moved():
    for extra in ({"status": "in_progress"}, {"activeRun": {"id": "x"}}):
        desk = Desk(TEAM, [ticket()])
        go(desk)
        desk.issues["issue-CAM-1"].update(extra)
        desk.runs = [limit_run("id-tarik")]
        writes = len(desk.writes)
        assert go(desk) == {}
        assert len(desk.writes) == writes


def test_a_ticket_with_a_finished_run_is_not_moved_but_a_429_run_does_not_count():
    desk = Desk(TEAM, [ticket()])
    go(desk)
    done = {
        **limit_run("id-tarik", "ok"),
        "status": "succeeded",
        "issueId": "issue-CAM-1",
    }
    done.update(error=None, errorCode=None)
    failed = {**limit_run("id-tarik", "hit"), "issueId": "issue-CAM-1"}
    desk.runs = [failed, done]
    # the success is older than the cooldown start, so the group still cools
    done["finishedAt"] = stamp(NOW - timedelta(hours=2))
    assert go(desk) == {}
    desk.runs = [failed]
    assert go(desk) == {"routing:CAM-1": "routed to nia"}


def test_a_paperclip_api_429_cools_nothing():
    api = {**limit_run("id-tarik"), "error": "HTTP 429 from /api/issues/x: slow down"}
    desk = Desk(TEAM, [ticket()], [api])
    assert go(desk) == {"routing:CAM-1": "routed to tarik"}


def test_the_router_writes_only_the_assignee_and_comments():
    desk = Desk(TEAM, [ticket()], [limit_run("id-tarik")])
    go(desk)
    for kind, _, body in desk.writes:
        assert kind == "COMMENT" or set(body) == {"assigneeAgentId"}
    assert "assigneeAdapterOverrides" not in json.dumps(desk.writes)


def test_a_race_with_a_person_assigning_the_ticket_backs_off():
    desk = Desk(TEAM, [ticket()])
    real = desk.__call__

    def racing(path, body=None, method=None):
        if method is None and path.endswith("/issue-CAM-1"):
            desk.issues["issue-CAM-1"]["assigneeAgentId"] = "id-nia"
        return real(path, body, method)

    assert go(racing) == {}
    assert desk.writes == []


def test_one_failing_ticket_does_not_stop_the_others():
    desk = Desk(TEAM, [ticket("CAM-1"), ticket("CAM-2")])
    real = desk.__call__

    def broken(path, body=None, method=None):
        if method == "PATCH" and path.endswith("issue-CAM-1"):
            raise RuntimeError("PATCH returned HTTP 429")
        return real(path, body, method)

    done = router.run(broken, router.Place("co", LEAD), ROUTING, NOW)
    assert done["routing:CAM-1"].startswith("failed")
    assert done["routing:CAM-2"] == "routed to tarik"


def test_disabled_routing_does_nothing():
    desk = Desk(TEAM, [ticket()])
    assert go(desk, routing={**ROUTING, "enabled": False}) == {}
    assert desk.writes == []


def test_unavailable_agents_and_unknown_pools():
    paused = [agent("tarik", "standard", "a", pausedAt="2026-12-09T00:00:00Z")]
    desk = Desk(paused, [ticket(), ticket("CAM-2", labels=("pool:ghost",))])
    assert go(desk) == {"routing:CAM-1": "waiting", "routing:CAM-2": "unknown-pool"}


def test_more_than_one_page_of_open_tickets_is_counted():
    busy = [
        ticket(f"CAM-{n}", labels=(), status="in_progress", assigneeAgentId="id-tarik")
        for n in range(150)
    ]
    desk = Desk(TEAM, [*busy, ticket("CAM-900")])
    assert go(desk) == {"routing:CAM-900": "routed to nia"}


def test_the_phase_runs_before_review_wake_and_a_failure_does_not_stop_it(tmp_path):
    target = reconcile.Target("o/r", "co", "proj", "qa", lead=LEAD)
    path = tmp_path / "routing.json"
    path.write_text(json.dumps(ROUTING))
    desk = Desk(TEAM, [ticket()])
    assert reconcile.route_phase(desk, target, str(path)) == {
        "routing:CAM-1": "routed to tarik"
    }
    assert reconcile.route_phase(desk, target, "") == {}
    bad = reconcile.route_phase(desk, target, str(tmp_path / "missing.json"))
    assert bad["routing"].startswith("failed")


def test_the_unit_passes_the_routing_file_only_when_routing_is_on(tmp_path):
    place = delivery.Place("http://f", "o/r", "co", "proj")
    assert "--routing" not in delivery.Options(place, "rev").command()
    here = delivery.Options(place, "rev", environment=tmp_path / "delivery.env")
    assert "--routing" not in here.command()
    assert routing_config.stage(tmp_path, None) is None
    staged = routing_config.stage(tmp_path, ROUTING)
    assert here.command().endswith(f"--routing {staged}")
    assert staged is not None
    assert json.loads(staged.read_text()) == ROUTING
    assert oct(staged.stat().st_mode & 0o777) == "0o600"
    assert routing_config.stage(tmp_path, {**ROUTING, "enabled": False}) is None
    assert not staged.exists()
    assert "--routing" not in here.command()


@pytest.mark.parametrize("bad", [None, {}])
def test_an_absent_routing_block_is_a_no_op(bad):
    assert router.run(Desk(TEAM, [ticket()]), router.Place("co"), bad) == {}


def test_a_malformed_ticket_does_not_stop_the_others():
    desk = Desk(TEAM, [ticket("CAM-1"), ticket("CAM-2")])
    real = desk.__call__

    def broken(path, body=None, method=None):
        if path.endswith("issue-CAM-1/comments") and method is None:
            raise KeyError("surprise")
        return real(path, body, method)

    done = router.run(broken, router.Place("co", LEAD), ROUTING, NOW)
    assert done["routing:CAM-1"].startswith("failed")
    assert done["routing:CAM-2"] == "routed to tarik"


@pytest.mark.parametrize(
    "config", [{"enabled": True}, {"enabled": True, "pools": {}}, [1, 2]]
)
def test_a_malformed_config_is_reported_and_never_raises(tmp_path, config):
    target = reconcile.Target("o/r", "co", "proj", "qa", lead=LEAD)
    path = tmp_path / "routing.json"
    path.write_text(json.dumps(config))
    out = reconcile.route_phase(Desk(TEAM, [ticket()]), target, str(path))
    assert out["routing"].startswith("failed")


def test_the_reviewer_pool_skips_a_cooled_member_from_the_same_ledger():
    from control_plane.delivery import pool

    desk = Desk(TEAM, [], [limit_run("id-nia")])
    roster = pool.build(desk, "co", ROUTING, "engineer", NOW)
    assert roster.replaceable == {"id-nia"}
    assert "nia" in roster.out["id-nia"]
    assert set(roster.members) == {"id-tarik", "id-nia", "id-jun"}
    assert "id-nia" not in roster.ranked
    assert roster.ranked[0] == "id-jun"
    assert roster.choose().agent == "id-jun"
    assert desk.writes == []
    with pytest.raises(ValueError, match="not a routing pool"):
        pool.build(desk, "co", ROUTING, "qa", NOW)


def test_truncated_lookback_holds_routing(monkeypatch):
    from control_plane.routing import availability

    monkeypatch.setattr(
        availability, "lookback", lambda fetch, now, max_hours: ([], True)
    )
    desk = Desk(TEAM, [ticket()])
    with pytest.raises(RuntimeError, match="truncated"):
        router.run(desk, router.Place("co", "lead"), ROUTING, NOW)
    assert desk.writes == []


@pytest.mark.parametrize(
    ("mode", "chosen", "detail"),
    [
        ("valid", "zeta", "zeta: n=9, score=0.7"),
        ("missing", "alpha", "snapshot_missing"),
        ("bad", "alpha", "snapshot_invalid"),
        ("stale", "alpha", "snapshot_stale"),
    ],
)
def test_reconciler_uses_the_optional_snapshot_next_to_routing(
    tmp_path, mode, chosen, detail
):
    from control_plane import identity_score

    roster = [agent("alpha", "standard", "a"), agent("zeta", "standard", "b")]
    desk = Desk(roster, [ticket()])
    routing_path = tmp_path / "routing.json"
    routing_path.write_text(json.dumps(ROUTING))
    path = tmp_path / identity_score.FILENAME
    if mode == "bad":
        path.write_text("{")
    elif mode != "missing":
        when = datetime.now(UTC) - timedelta(hours=48 if mode == "stale" else 0)
        path.write_text(
            json.dumps(
                {
                    "schema": identity_score.SCHEMA,
                    "generated_at": stamp(when),
                    "scores": {
                        "engineer": {
                            "alpha": {"n": 5, "score": 0.3},
                            "zeta": {"n": 9, "score": 0.7},
                        }
                    },
                }
            )
        )
    target = reconcile.Target("o/r", "co", "proj", "qa")
    assert reconcile.route_phase(desk, target, str(routing_path)) == {
        "routing:CAM-1": f"routed to {chosen}"
    }
    assert detail in desk.comments["issue-CAM-1"][-1]["body"]


# CAM-1428: ownership is checked before any routing write.
def test_ownership_skips_operator_and_unassigned_duplicates_without_writes(capsys):
    from tests.test_ownership import POLICY

    routing = {**ROUTING, "ownership": POLICY}
    for extra in (
        {"assigneeAgentId": "operator"},
        {},
    ):
        desk = Desk(
            TEAM,
            [ticket(body="Research program: research-program-1", **extra)],
        )
        result = go(desk, routing=routing)
        assert result["routing:CAM-1"].startswith("ownership:")
        assert desk.writes == []
        assert desk.comments == {}
    captured = capsys.readouterr()
    assert "ownership:" in captured.err
    assert "ownership:" not in captured.out


def test_ownership_allows_an_unrelated_owned_defect():
    from tests.test_ownership import POLICY

    desk = Desk(TEAM, [ticket(projectId="owned-project")])
    result = go(desk, routing={**ROUTING, "ownership": POLICY})
    assert result["routing:CAM-1"] == "routed to tarik"


def test_uncertain_ownership_does_not_wait_or_escalate():
    from tests.test_ownership import POLICY

    desk = Desk(TEAM, [ticket()])
    result = go(desk, routing={**ROUTING, "ownership": POLICY})
    assert result["routing:CAM-1"].startswith("ownership:uncertain")
    assert desk.writes == []
    assert desk.comments == {}
