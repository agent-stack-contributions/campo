"""Local model health drives auto-pause and auto-resume of pooled agents."""

from datetime import UTC, datetime
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest

from control_plane.routing import availability, pauses, router

NOW = datetime(2026, 12, 9, 5, 0, tzinfo=UTC)
LOCAL = {"local-a": "http://h:1/v1", "local-b": "http://h:2/v1"}


def stamp(value: datetime) -> str:
    return value.isoformat().replace("+00:00", "Z")


def agent(ident: str, model: str, **extra: Any) -> dict[str, Any]:
    return {
        "id": ident,
        "status": "idle",
        "pausedAt": None,
        "metadata": {"campoModel": model},
        **extra,
    }


class Desk:
    """A Paperclip double that records pause, resume, and metadata writes."""

    def __init__(self, agents: list[dict[str, Any]]) -> None:
        self.agents = {a["id"]: a for a in agents}
        self.calls: list[tuple[str, str, Any]] = []

    def __call__(self, path: str, body: Any = None, method: str | None = None) -> Any:
        parts = path.split("/")
        self.calls.append((method or "GET", path, body))
        who = parts[-1] if parts[-2] == "agents" else parts[-2]
        if path.endswith("/pause"):
            self.agents[who]["status"] = "paused"
            self.agents[who]["pausedAt"] = stamp(NOW)
            return {}
        if path.endswith("/resume"):
            self.agents[who]["status"] = "idle"
            self.agents[who]["pausedAt"] = None
            return {}
        if method == "PATCH":
            self.agents[who].update(body)
        return self.agents.get(who)


def healthy(url: str) -> bool:
    return True


def down(url: str) -> bool:
    return False


def test_local_endpoint_down_auto_pauses_the_bound_member():
    desk = Desk([agent("a", "local-a")])
    done = pauses.reconcile_pauses(desk, list(desk.agents.values()), NOW, LOCAL, down)
    assert done == {"a": "paused"}
    meta = desk.agents["a"]["metadata"]
    assert meta[pauses.PAUSE_REASON] == pauses.MODEL_UNAVAILABLE
    assert pauses.RESUMES_AT not in meta
    assert desk.agents["a"]["status"] == "paused"


@pytest.mark.parametrize("status", ["running", "error"])
def test_active_non_idle_members_auto_pause_when_the_endpoint_is_down(status):
    member = agent("a", "local-a", status=status)
    desk = Desk([member])
    done = pauses.reconcile_pauses(desk, list(desk.agents.values()), NOW, LOCAL, down)
    assert done == {"a": "paused"}
    meta = desk.agents["a"]["metadata"]
    assert meta[pauses.PAUSE_REASON] == pauses.MODEL_UNAVAILABLE
    assert desk.agents["a"]["status"] == "paused"


def test_pause_rolls_back_when_the_metadata_patch_fails():
    desk = Desk([agent("a", "local-a")])
    real = desk.__call__

    def failing(path: str, body: Any = None, method: str | None = None) -> Any:
        if method == "PATCH":
            raise RuntimeError("PATCH 500")
        return real(path, body, method)

    done = pauses.reconcile_pauses(
        failing, list(desk.agents.values()), NOW, LOCAL, down
    )
    assert done["a"].startswith("failed")
    # The pause was undone, so the member is not stranded paused.
    assert desk.agents["a"]["status"] == "idle"
    assert desk.agents["a"]["pausedAt"] is None
    assert any(call[1].endswith("/resume") for call in desk.calls)


def test_manual_and_quota_pauses_are_preserved_when_an_endpoint_is_down():
    when = datetime(2026, 12, 9, 6, 0, tzinfo=UTC)
    manual = agent("m", "local-a", status="paused", pausedAt=stamp(NOW))
    manual["metadata"][pauses.PAUSE_REASON] = pauses.MANUAL
    quota = agent("q", "local-a", status="paused", pausedAt=stamp(NOW))
    quota["metadata"][pauses.PAUSE_REASON] = pauses.QUOTA
    quota["metadata"][pauses.RESUMES_AT] = stamp(when)
    desk = Desk([manual, quota])
    done = pauses.reconcile_pauses(desk, list(desk.agents.values()), NOW, LOCAL, down)
    assert done == {}
    assert desk.agents["m"]["metadata"][pauses.PAUSE_REASON] == pauses.MANUAL
    assert desk.agents["q"]["metadata"][pauses.PAUSE_REASON] == pauses.QUOTA


def test_local_endpoint_recovery_auto_resumes_the_model_paused_member():
    paused = agent("a", "local-a", status="paused", pausedAt=stamp(NOW))
    paused["metadata"][pauses.PAUSE_REASON] = pauses.MODEL_UNAVAILABLE
    desk = Desk([paused])
    done = pauses.reconcile_pauses(
        desk, list(desk.agents.values()), NOW, LOCAL, healthy
    )
    assert done == {"a": "resumed"}
    assert pauses.PAUSE_REASON not in desk.agents["a"]["metadata"]
    assert desk.agents["a"]["status"] == "idle"


def test_recovery_leaves_manual_and_quota_pauses_in_place():
    manual = agent("m", "local-a", status="paused", pausedAt=stamp(NOW))
    manual["metadata"][pauses.PAUSE_REASON] = pauses.MANUAL
    quota = agent("q", "local-b", status="paused", pausedAt=stamp(NOW))
    quota["metadata"][pauses.PAUSE_REASON] = pauses.QUOTA
    quota["metadata"][pauses.RESUMES_AT] = stamp(NOW)
    desk = Desk([manual, quota])
    done = pauses.reconcile_pauses(
        desk, list(desk.agents.values()), NOW, LOCAL, healthy
    )
    # The quota member is due, so only it resumes; the manual member stays.
    assert done == {"q": "resumed"}
    assert desk.agents["m"]["metadata"][pauses.PAUSE_REASON] == pauses.MANUAL


def test_an_endpoint_is_probed_once_per_tick():
    calls: list[str] = []

    def probe(url: str) -> bool:
        calls.append(url)
        return False

    agents = [agent("a", "local-a"), agent("b", "local-a"), agent("c", "local-b")]
    desk = Desk(agents)
    pauses.reconcile_pauses(desk, list(desk.agents.values()), NOW, LOCAL, probe)
    # Each endpoint is probed at most once across both pause and resume phases.
    assert sorted(calls) == ["http://h:1/v1", "http://h:2/v1"]


# --- Router integration ---------------------------------------------------


ROUTING = {
    "enabled": True,
    "pools": {
        "engineer": {
            "models": ["local-a", "local-b"],
            "default_tier": "standard",
            "max_open": {"junior": 1, "standard": 1, "senior": 2},
            "standby": "local-b",
        }
    },
    "cooldown": {"default_minutes": 30, "max_hours": 168},
    "escalate_after_hours": 4,
    "groups": {"local-a": "qg-a", "local-b": "qg-b"},
    "local": LOCAL,
}


def router_agent(ident: str, seniority: str, model: str) -> dict[str, Any]:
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
    }


class RouterDesk:
    """A Paperclip double for a full router pass with a controllable probe."""

    def __init__(self, agents: list[dict[str, Any]], issues: list[dict[str, Any]]):
        self.agents = agents
        self.issues = {i["id"]: i for i in issues}
        self.comments: dict[str, list[dict[str, Any]]] = {}
        self.runs: list[dict[str, Any]] = []
        self.down: set[str] = set()

    def probe(self, url: str) -> bool:
        return url not in self.down

    def __call__(self, path: str, body: Any = None, method: str | None = None) -> Any:
        url = urlsplit(path)
        query = {k: v[0] for k, v in parse_qs(url.query).items()}
        parts = url.path.split("/")
        if url.path.endswith("/agents"):
            return self.agents
        if url.path.endswith("/heartbeat-runs"):
            offset, limit = int(query["offset"]), int(query["limit"])
            return self.runs[offset : offset + limit]
        if url.path.endswith("/pause"):
            who = parts[-2]
            self._set(who, status="paused", pausedAt=stamp(NOW))
            return {}
        if url.path.endswith("/resume"):
            who = parts[-2]
            self._set(who, status="idle", pausedAt=None)
            return {}
        if parts[-1] == "comments":
            return self._comment(parts[-2], body)
        if url.path.endswith("/issues"):
            wanted = set(query["status"].split(","))
            rows = [i for i in self.issues.values() if i["status"] in wanted]
            offset, limit = int(query["offset"]), int(query["limit"])
            return rows[offset : offset + limit]
        if parts[-2] == "agents":
            if method == "PATCH":
                self._set(parts[-1], **body)
            return self._agent(parts[-1])
        issue = self.issues[parts[-1]]
        if method == "PATCH":
            issue.update(body)
        return issue

    def _agent(self, who: str) -> dict[str, Any]:
        for a in self.agents:
            if a["id"] == who:
                return a
        raise KeyError(who)

    def _set(self, who: str, **fields: Any) -> None:
        for a in self.agents:
            if a["id"] == who:
                a.update(fields)

    def _comment(self, issue: str, body: Any) -> Any:
        if body is None:
            return self.comments.get(issue, [])
        row = {"body": body["body"], "createdAt": stamp(NOW)}
        self.comments.setdefault(issue, []).append(row)
        return row


def ticket() -> dict[str, Any]:
    return {
        "id": "issue-TEST-9",
        "identifier": "TEST-9",
        "status": "todo",
        "assigneeAgentId": None,
        "assigneeUserId": None,
        "labels": [{"name": "pool:engineer"}],
        "createdAt": stamp(NOW),
    }


def test_router_pauses_on_a_down_endpoint_and_hands_off_to_the_standby(monkeypatch):
    primary = router_agent("tarik", "standard", "local-a")
    standby = router_agent("nia", "senior", "local-b")
    desk = RouterDesk([primary, standby], [ticket()])
    monkeypatch.setattr(availability, "models_probe", lambda *a, **k: desk.probe)
    desk.down.add(LOCAL["local-a"])  # only the primary's local endpoint is down

    done = router.run(desk, router.Place("co", "lead"), ROUTING, NOW)

    assert done["availability:id-tarik"] == "paused"
    assert desk.agents[0]["metadata"][pauses.PAUSE_REASON] == pauses.MODEL_UNAVAILABLE
    assert done["routing:TEST-9"] == "routed to standby id-nia"


def test_model_resumes_skips_non_paused_member_with_stale_metadata():
    stale = agent("a", "local-a", status="idle")
    stale["metadata"][pauses.PAUSE_REASON] = pauses.MODEL_UNAVAILABLE
    desk = Desk([stale])
    done = pauses.reconcile_pauses(
        desk, list(desk.agents.values()), NOW, LOCAL, healthy
    )
    assert done == {}
    assert desk.calls == []


def test_reconcile_pauses_probes_each_local_url_at_most_once_per_tick():
    active = agent("a", "local-a", status="idle")
    paused = agent("b", "local-a", status="paused", pausedAt=stamp(NOW))
    paused["metadata"][pauses.PAUSE_REASON] = pauses.MODEL_UNAVAILABLE
    desk = Desk([active, paused])
    calls: list[str] = []

    def counting_probe(url: str) -> bool:
        calls.append(url)
        return True

    done = pauses.reconcile_pauses(
        desk, list(desk.agents.values()), NOW, LOCAL, counting_probe
    )
    assert done == {"b": "resumed"}
    assert calls == [LOCAL["local-a"]]


@pytest.mark.parametrize("lifecycle", ["pausing", "resuming", "verifying"])
def test_resumes_defer_while_paperclip_lifecycle_is_transitional(lifecycle):
    quota_member = agent(
        "q", "local-a", status="paused", pausedAt=stamp(NOW), lifecycleState=lifecycle
    )
    quota_member["metadata"][pauses.PAUSE_REASON] = pauses.QUOTA
    quota_member["metadata"][pauses.RESUMES_AT] = stamp(NOW)
    model_member = agent(
        "m", "local-a", status="paused", pausedAt=stamp(NOW), lifecycleState=lifecycle
    )
    model_member["metadata"][pauses.PAUSE_REASON] = pauses.MODEL_UNAVAILABLE
    desk = Desk([quota_member, model_member])
    done = pauses.reconcile_pauses(
        desk, list(desk.agents.values()), NOW, LOCAL, healthy
    )
    assert done == {}
    assert desk.calls == []


def test_reconcile_pauses_defers_during_pausing_then_resumes_once_settled():
    member = agent(
        "m", "local-a", status="paused", pausedAt=stamp(NOW), lifecycleState="pausing"
    )
    member["metadata"][pauses.PAUSE_REASON] = pauses.MODEL_UNAVAILABLE
    member["metadata"][pauses.RESUMES_AT] = stamp(NOW)
    desk = Desk([member])

    tick1 = pauses.reconcile_pauses(
        desk, list(desk.agents.values()), NOW, LOCAL, healthy
    )
    assert tick1 == {}
    assert desk.calls == []

    member["lifecycleState"] = "paused"
    tick2 = pauses.reconcile_pauses(
        desk, list(desk.agents.values()), NOW, LOCAL, healthy
    )
    assert tick2 == {"m": "resumed"}
    assert any(
        method == "POST" and path == "/api/agents/m/resume"
        for method, path, _body in desk.calls
    )
    assert pauses.PAUSE_REASON not in desk.agents["m"]["metadata"]
    assert pauses.RESUMES_AT not in desk.agents["m"]["metadata"]


@pytest.mark.parametrize("lifecycle", ["pausing", "resuming", "verifying"])
def test_due_resumes_defers_while_lifecycle_is_transitional(lifecycle):
    member = agent(
        "q", "local-a", status="paused", pausedAt=stamp(NOW), lifecycleState=lifecycle
    )
    member["metadata"][pauses.PAUSE_REASON] = pauses.QUOTA
    member["metadata"][pauses.RESUMES_AT] = stamp(NOW)
    assert pauses.due_resumes([member], NOW) == []


@pytest.mark.parametrize("lifecycle", ["paused", None])
def test_due_resumes_resumes_settled_quota_pause(lifecycle):
    extra: dict[str, Any] = {"status": "paused", "pausedAt": stamp(NOW)}
    if lifecycle is not None:
        extra["lifecycleState"] = lifecycle
    member = agent("q", "local-a", **extra)
    member["metadata"][pauses.PAUSE_REASON] = pauses.QUOTA
    member["metadata"][pauses.RESUMES_AT] = stamp(NOW)
    assert pauses.due_resumes([member], NOW) == ["q"]


@pytest.mark.parametrize("lifecycle", ["pausing", "resuming", "verifying"])
def test_model_resumes_defers_while_lifecycle_is_transitional(lifecycle):
    member = agent(
        "m", "local-a", status="paused", pausedAt=stamp(NOW), lifecycleState=lifecycle
    )
    member["metadata"][pauses.PAUSE_REASON] = pauses.MODEL_UNAVAILABLE
    assert pauses.model_resumes([member], LOCAL, healthy) == []


@pytest.mark.parametrize("lifecycle", ["paused", None])
def test_model_resumes_resumes_settled_model_pause(lifecycle):
    extra: dict[str, Any] = {"status": "paused", "pausedAt": stamp(NOW)}
    if lifecycle is not None:
        extra["lifecycleState"] = lifecycle
    member = agent("m", "local-a", **extra)
    member["metadata"][pauses.PAUSE_REASON] = pauses.MODEL_UNAVAILABLE
    assert pauses.model_resumes([member], LOCAL, healthy) == ["m"]
