"""Tests for quota-aware auto-pause/resume and pool/standby routing."""

import json
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import parse_qs, urlsplit

from control_plane.review_wake import pool
from control_plane.routing import availability as av
from control_plane.routing import router, standby

NOW = datetime(2026, 12, 9, 5, 0, tzinfo=UTC)
LEAD = "lead-agent"
LIMIT = "HTTP 429: Incomplete upstream response (status 429): resets 7:50am (UTC)"


def stamp(value: datetime) -> str:
    return value.isoformat().replace("+00:00", "Z")


def usage_error(resets: int) -> str:
    """A provider 429 error carrying the structured usage-limit payload."""
    payload = {
        "error": {
            "type": "usage_limit_reached",
            "message": "The usage limit has been reached",
            "resets_at": resets,
        }
    }
    return "HTTP 429: litellm.RateLimitError: " + json.dumps(payload)


# --- Quota reset parsing --------------------------------------------------


def test_parse_resets_at_reads_the_unix_time():
    when = int(datetime(2026, 12, 9, 7, 50, tzinfo=UTC).timestamp())
    assert av.parse_resets_at(usage_error(when)) == datetime(
        2026, 12, 9, 7, 50, tzinfo=UTC
    )


def test_parse_resets_at_ignores_a_non_quota_error():
    assert av.parse_resets_at("HTTP 429: Too many requests") is None
    assert av.parse_resets_at('{"error": {"type": "other"}}') is None


def test_parse_resets_at_ignores_a_payload_without_a_reset():
    text = '{"error": {"type": "usage_limit_reached", "message": "no time"}}'
    assert av.parse_resets_at(text) is None


# --- Auto-pause with resumes_at ------------------------------------------


def agent(ident: str, **extra: Any) -> dict[str, Any]:
    return {
        "id": ident,
        "status": "idle",
        "pausedAt": None,
        "metadata": {"campoModel": "m1", "campoIdentity": ident},
        **extra,
    }


def test_quota_pauses_finds_an_error_member_with_a_future_reset():
    when = int((NOW + timedelta(hours=1)).timestamp())
    agents = [agent("a", status="error", errorReason=usage_error(when))]
    pauses = av.quota_pauses(agents, NOW)
    assert len(pauses) == 1
    assert pauses[0].agent == "a"
    assert pauses[0].reason == "quota"
    assert pauses[0].resumes_at == datetime.fromtimestamp(when, tz=UTC)


def test_quota_pauses_skips_a_past_reset_and_a_running_member():
    past = int((NOW - timedelta(hours=1)).timestamp())
    future = int((NOW + timedelta(hours=1)).timestamp())
    agents = [
        agent("past", status="error", errorReason=usage_error(past)),
        agent("running", status="running", errorReason=usage_error(future)),
        agent("paused", status="paused", errorReason=usage_error(future)),
    ]
    assert av.quota_pauses(agents, NOW) == []


def test_reconcile_pauses_writes_quota_reason_and_resumes_at():
    when = NOW + timedelta(hours=2)
    desk = PauseDesk(
        [agent("a", status="error", errorReason=usage_error(int(when.timestamp())))]
    )
    done = av.reconcile_pauses(desk, list(desk.agents.values()), NOW)
    assert done == {"a": "paused"}
    meta = desk.agents["a"]["metadata"]
    assert meta[av.PAUSE_REASON] == "quota"
    assert av.moment(meta[av.RESUMES_AT]) == when
    assert ("POST", "a", None) in desk.writes


# --- Manual-pause preservation -------------------------------------------


def test_a_manually_paused_member_is_never_resumed():
    when = NOW - timedelta(hours=1)  # window already reset
    agents = [
        agent(
            "m",
            status="paused",
            pausedAt=stamp(NOW),
            metadata={
                "campoModel": "m1",
                av.PAUSE_REASON: "manual",
                av.RESUMES_AT: stamp(when),
            },
        )
    ]
    assert av.due_resumes(agents, NOW) == []
    desk = PauseDesk(agents)
    assert av.reconcile_pauses(desk, agents, NOW) == {}


def test_a_quota_member_is_not_double_paused():
    when = NOW + timedelta(hours=1)
    agents = [
        agent(
            "q",
            status="paused",
            pausedAt=stamp(NOW),
            errorReason=usage_error(int(when.timestamp())),
        )
    ]
    assert av.quota_pauses(agents, NOW) == []


# --- Auto-resume after resets_at -----------------------------------------


def test_due_resumes_lists_a_quota_member_past_its_reset():
    reset = NOW - timedelta(minutes=1)
    agents = [
        agent(
            "q",
            status="paused",
            pausedAt=stamp(NOW - timedelta(hours=3)),
            metadata={av.PAUSE_REASON: "quota", av.RESUMES_AT: stamp(reset)},
        )
    ]
    assert av.due_resumes(agents, NOW) == ["q"]
    desk = PauseDesk(agents)
    assert av.reconcile_pauses(desk, agents, NOW) == {"q": "resumed"}
    assert desk.agents["q"]["metadata"] == {}
    assert ("POST", "q", None) in desk.writes


def test_due_resumes_waits_until_the_reset():
    reset = NOW + timedelta(minutes=5)
    agents = [
        agent(
            "q",
            status="paused",
            metadata={av.PAUSE_REASON: "quota", av.RESUMES_AT: stamp(reset)},
        )
    ]
    assert av.due_resumes(agents, NOW) == []


ROUTING: dict[str, Any] = {
    "enabled": True,
    "pools": {
        "engineer": {
            "models": ["a", "b", "c"],
            "standby": "",
            "default_tier": "standard",
            "max_open": {"junior": 1, "standard": 1, "senior": 2},
        }
    },
    "cooldown": {"default_minutes": 30, "max_hours": 168},
    "escalate_after_hours": 4,
    "groups": {"a": "qg-a", "b": "qg-b", "c": "qg-c"},
    "local": {},
}


class PauseDesk:
    """A Paperclip double for the pause/resume endpoints, recording writes."""

    def __init__(self, agents: list[dict[str, Any]]) -> None:
        self.agents = {a["id"]: a for a in agents}
        self.writes: list[tuple[str, str, Any]] = []

    def __call__(self, path: str, body: Any = None, method: str | None = None) -> Any:
        parts = path.strip("/").split("/")
        if parts[-1] in {"pause", "resume"} and method == "POST":
            who = parts[-2]
            self.writes.append((method, who, None))
            self.agents[who]["status"] = "paused" if parts[-1] == "pause" else "idle"
            return {}
        if "agents" in parts:
            who = parts[-1]
            if method == "PATCH":
                self.writes.append(("PATCH", who, body))
                self.agents[who]["metadata"] = body["metadata"]
                return self.agents[who]
        return self.agents.get(parts[-1])


class Desk:
    """A Paperclip double that records every write (agents, issues, runs)."""

    def __init__(
        self,
        agents: list[dict[str, Any]],
        issues: list[dict[str, Any]] | None = None,
        runs: Any = (),
    ) -> None:
        self.agents = agents
        self.issues = {i["id"]: i for i in (issues or [])}
        self.comments: dict[str, list[dict[str, Any]]] = {}
        self.runs = list(runs)
        self.writes: list[tuple[str, str, Any]] = []
        self.clock = NOW

    def __call__(self, path: str, body: Any = None, method: str | None = None) -> Any:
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
            return rows[offset : offset + limit]
        if parts[-1] == "comments":
            return self.comment(parts[-2], body)
        issue = self.issues[parts[-1]]
        if method == "PATCH":
            self.writes.append(("PATCH", issue["id"], body))
            issue.update(body)
        return issue

    def comment(self, issue: str, body: Any) -> Any:
        if body is None:
            return self.comments.get(issue, [])
        self.writes.append(("COMMENT", issue, body))
        row = {"body": body["body"], "createdAt": stamp(self.clock)}
        self.comments.setdefault(issue, []).append(row)
        return row


def ticket(
    ident: str = "CAM-1", labels: Any = ("pool:engineer",), **extra: Any
) -> dict[str, Any]:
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


def go(desk: Desk, now: datetime = NOW, routing: Any = ROUTING) -> dict[str, str]:
    desk.clock = now
    return router.run(desk, router.Place("co", LEAD), routing, now)


# --- Pool filtering skips paused/error agents ----------------------------


def member(ident: str, seniority: str, model: str, **extra: Any) -> dict[str, Any]:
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


def test_pool_filters_paused_and_error_agents():
    team = [
        member("tarik", "standard", "a"),
        member("nia", "senior", "b", status="paused", pausedAt=stamp(NOW)),
        member("jun", "junior", "c", status="error", errorReason="boom"),
    ]
    members = router.pool_members(team, ROUTING["pools"])
    # pool_members keeps all live agents; availability marks paused/error out.
    facts_unavailable = {
        "id-nia": av.Unavailable("id-nia", "agent status is paused"),
        "id-jun": av.Unavailable("id-jun", "agent status is error"),
    }
    free = [a for a in members["engineer"] if str(a["id"]) not in facts_unavailable]
    assert [a["id"] for a in free] == ["id-tarik"]

    free = [a for a in members["engineer"] if str(a["id"]) not in facts_unavailable]
    assert [a["id"] for a in free] == ["id-tarik"]


def test_pool_members_holds_the_standby_out_of_primary_selection():
    team = [
        member("tarik", "standard", "a"),
        member("standby", "senior", "s"),
    ]
    pools = {
        "engineer": {
            **ROUTING["pools"]["engineer"],
            "standby": "s",
        }
    }
    members = router.pool_members(team, pools)
    # The standby stays in `members` so the handoff can find it, but `pick` and
    # the reviewer pool both drop it before ranking.
    assert [a["id"] for a in members["engineer"]] == ["id-tarik", "id-standby"]


def test_pool_members_keeps_every_member_when_no_standby_is_declared():
    team = [member("tarik", "standard", "a"), member("other", "senior", "b")]
    members = router.pool_members(team, ROUTING["pools"])
    assert [a["id"] for a in members["engineer"]] == ["id-tarik", "id-other"]


# --- A stalled pool hands off to the standby, end to end ------------------


STANDBY_ROUTING: dict[str, Any] = {
    **ROUTING,
    "pools": {
        "engineer": {**ROUTING["pools"]["engineer"], "standby": "s"},
    },
    "groups": {**ROUTING["groups"], "s": "qg-s"},
}


def standby_team(*extra: dict[str, Any]) -> list[dict[str, Any]]:
    return [member("tarik", "standard", "a"), member("standby", "senior", "s"), *extra]


def cooldown_run(who: str, ident: str = "r1") -> dict[str, Any]:
    """A failed run that puts `who`'s quota group into a cooldown."""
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


def test_a_free_primary_is_chosen_over_an_available_standby():
    desk = Desk(standby_team(), [ticket()])
    assert go(desk, routing=STANDBY_ROUTING) == {"routing:CAM-1": "routed to tarik"}
    assert desk.issues["issue-CAM-1"]["assigneeAgentId"] == "id-tarik"


def test_every_primary_unavailable_routes_the_ticket_to_the_standby():
    desk = Desk(standby_team(), [ticket()], [cooldown_run("id-tarik")])
    assert go(desk, routing=STANDBY_ROUTING) == {
        "routing:CAM-1": "routed to standby id-standby"
    }
    assert desk.issues["issue-CAM-1"]["assigneeAgentId"] == "id-standby"
    note = desk.comments["issue-CAM-1"][0]["body"]
    # The handoff writes the standard routing marker, so the next pass can move
    # the ticket again if the standby itself becomes unavailable.
    assert "<!-- campo:routing:CAM-1:id-standby:1 -->" in note
    assert "no primary member is available" in note


def test_a_handed_off_ticket_is_not_re_routed_while_the_standby_is_free():
    desk = Desk(standby_team(), [ticket()], [cooldown_run("id-tarik")])
    go(desk, routing=STANDBY_ROUTING)
    writes = len(desk.writes)
    assert go(desk, routing=STANDBY_ROUTING) == {}
    assert len(desk.writes) == writes


def test_a_standby_handed_off_ticket_is_left_alone_while_the_standby_is_free():
    desk = Desk(standby_team(), [ticket()], [cooldown_run("id-tarik")])
    go(desk, routing=STANDBY_ROUTING)
    writes = len(desk.writes)
    # The marker names the standby, so the ticket is router-owned and stays put.
    assert go(desk, routing=STANDBY_ROUTING) == {}
    assert len(desk.writes) == writes
    assert desk.issues["issue-CAM-1"]["assigneeAgentId"] == "id-standby"


def test_two_stalled_tickets_share_the_standby_without_ignoring_its_load():
    desk = Desk(
        standby_team(),
        [ticket("CAM-1"), ticket("CAM-2")],
        [cooldown_run("id-tarik")],
    )
    done = go(desk, routing=STANDBY_ROUTING)
    # max_open for a senior is 2, so the standby takes both, and the second
    # handoff is numbered after the first.
    assert done == {
        "routing:CAM-1": "routed to standby id-standby",
        "routing:CAM-2": "routed to standby id-standby",
    }
    assert (
        "<!-- campo:routing:CAM-2:id-standby:1 -->"
        in (desk.comments["issue-CAM-2"][0]["body"])
    )


def test_a_senior_ticket_does_not_go_to_a_junior_standby():
    team = [member("tarik", "standard", "a"), member("standby", "junior", "s")]
    desk = Desk(team, [ticket(labels=("pool:engineer", "tier:senior"))])
    desk.runs = [cooldown_run("id-tarik")]
    assert go(desk, routing=STANDBY_ROUTING) == {"routing:CAM-1": "waiting"}
    assert desk.issues["issue-CAM-1"]["assigneeAgentId"] is None


def test_an_overloaded_standby_is_skipped():
    busy = [
        ticket("CAM-9", labels=(), status="in_progress", assigneeAgentId="id-standby"),
        ticket("CAM-10", labels=(), status="in_progress", assigneeAgentId="id-standby"),
        ticket("CAM-11", labels=(), status="in_progress", assigneeAgentId="id-standby"),
    ]
    desk = Desk(standby_team(), [ticket(), *busy], [cooldown_run("id-tarik")])
    assert go(desk, routing=STANDBY_ROUTING) == {"routing:CAM-1": "waiting"}


def test_standby_agent_is_none_without_a_standby_model():
    team = [member("tarik", "standard", "a")]
    facts = router.Facts(
        members=router.pool_members(team, ROUTING["pools"]),
        by_id={a["id"]: a for a in team},
        unavailable={"id-tarik": av.Unavailable("id-tarik", "quota")},
        cooling={},
        runs=[],
        open={},
    )
    assert standby.standby_agent("engineer", ROUTING, facts) is None


# --- The reviewer pool ranks primaries first, standby last -----------------


def review_desk(team: list[dict[str, Any]]) -> Desk:
    return Desk(team, [])


def test_review_pool_build_ranks_a_free_primary_over_the_standby():
    desk = review_desk(standby_team())
    roster = pool.build(desk, "co", STANDBY_ROUTING, "engineer", NOW)
    assert roster.ranked == ("id-tarik",)
    assert roster.standby == "id-standby"
    assert roster.choose().agent == "id-tarik"


def test_review_pool_build_falls_back_to_the_standby():
    desk = review_desk(standby_team())
    desk.runs = [cooldown_run("id-tarik")]
    roster = pool.build(desk, "co", STANDBY_ROUTING, "engineer", NOW)
    assert roster.ranked == ()
    assert roster.standby == "id-standby"
    assert roster.choose().agent == "id-standby"


def test_review_pool_build_names_a_cooling_standby_and_never_ranks_it():
    desk = review_desk(standby_team())
    desk.runs = [cooldown_run("id-tarik"), cooldown_run("id-standby", "r2")]
    roster = pool.build(desk, "co", STANDBY_ROUTING, "engineer", NOW)
    assert roster.ranked == ()
    assert roster.standby == ""
    assert "id-standby" in roster.out
    assert roster.choose().agent == ""


def test_review_pool_choose_falls_back_to_standby():
    roster = pool.Roster("qa", members=("a", "s"), ranked=(), standby="s")
    assert roster.choose().agent == "s"


def test_review_pool_choose_prefers_a_free_primary_over_standby():
    roster = pool.Roster("qa", members=("a", "s"), ranked=("a",), standby="s")
    assert roster.choose().agent == "a"
