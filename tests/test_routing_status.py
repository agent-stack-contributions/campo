"""The coverage view never changes direct assignments."""

import json

import pytest

from control_plane.routing import availability, config
from tests.test_routing_allowance import ROUTE, put
from tests.test_routing_router import NOW, Desk, agent, ticket


def test_lead_and_shared_group(tmp_path):
    lead = agent("chief", "senior", "a")
    lead["metadata"]["campoRole"] = "lead"
    desk = Desk(
        [lead, agent("one", "standard", "b"), agent("two", "standard", "b")],
        [ticket(assigneeAgentId="id-chief")],
    )
    path = config.stage(tmp_path, ROUTE)
    assert path
    for _ in range(2):
        rows = availability.report(desk, "co", path, "qa", NOW)
        assert [(r["role"], r["gap"]) for r in rows] == [
            ("engineer", "one quota group"),
            ("lead", "one eligible identity"),
        ]
    assert not desk.writes


def test_suggests_only_available_groups(tmp_path):
    desk = Desk([agent(k, "standard", k) for k in "ab"], [])
    path = config.stage(tmp_path, ROUTE)
    assert path
    put(tmp_path, "a", 1)
    put(tmp_path, "b", 80)
    assert (
        availability.report(desk, "co", path, "qa", NOW)[0]["suggested_group"] == "qg-b"
    )
    desk.agents[1]["status"] = "paused"
    assert (
        availability.report(desk, "co", path, "qa", NOW)[0]["suggested_group"] == "qg-a"
    )
    assert not desk.writes


def test_direct_roles_use_one_roster(tmp_path):
    lead = agent("chief", "junior", "a")
    lead["metadata"]["campoRole"] = "lead"
    blank = agent("blank", "standard", "b")
    blank["metadata"]["campoRole"] = " "
    desk = Desk([lead, blank], [])
    reads = 0

    def changing_roster(path, *args, **kwargs):
        nonlocal reads
        if path.endswith("/agents"):
            reads += 1
            if reads > 1:
                return [agent("chief", "junior", "a")]
        return desk(path, *args, **kwargs)

    path = config.stage(tmp_path, ROUTE)
    assert path
    rows = availability.report(changing_roster, "co", path, "qa", NOW)
    assert reads == 1
    assert {row["role"]: row["eligible"] for row in rows} == {
        "engineer": [],
        "lead": ["chief"],
    }

    desk.issues["busy"] = ticket(assigneeAgentId="id-chief")
    rows = availability.report(desk, "co", path, "qa", NOW)
    assert rows[1]["eligible"] == []
    assert rows[1]["gap"] == "none available"
    assert rows[1]["suggested_group"] is None


def test_status_cli_prints_json_and_requires_status(tmp_path, monkeypatch, capsys):
    desk = Desk([agent("one", "standard", "a")], [])
    path = config.stage(tmp_path, ROUTE)
    assert path
    monkeypatch.setattr(availability, "paperclip_from_env", lambda: desk)
    availability.main(
        [
            "status",
            "--routing",
            str(path),
            "--company-id",
            "co",
            "--reviewer-pool",
            "qa",
        ]
    )
    rows = json.loads(capsys.readouterr().out)
    assert [(r["role"], r["eligible"], r["gap"]) for r in rows] == [
        ("engineer", ["one"], "one eligible identity")
    ]
    assert not desk.writes
    with pytest.raises(SystemExit) as exc:
        availability.main([])
    assert exc.value.code == 2


def test_skips_direct_role_agent_with_ungrouped_model(tmp_path):
    ungrouped = agent("mystery", "standard", "unmapped-model")
    ungrouped["metadata"]["campoRole"] = "advisor"
    grouped = agent("chief", "standard", "a")
    grouped["metadata"]["campoRole"] = "lead"
    ungrouped_lead = agent("shadow", "standard", "unmapped-model")
    ungrouped_lead["metadata"]["campoRole"] = "lead"
    desk = Desk([ungrouped, grouped, ungrouped_lead], [])
    path = config.stage(tmp_path, ROUTE)
    assert path
    rows = {r["role"]: r for r in availability.report(desk, "co", path, "qa", NOW)}
    assert rows["advisor"]["eligible"] == []
    assert rows["advisor"]["groups"] == []
    assert rows["advisor"]["gap"] == "none available"
    assert rows["advisor"]["suggested_group"] is None
    assert rows["lead"]["eligible"] == ["chief"]
    assert rows["lead"]["groups"] == ["qg-a"]
    assert rows["lead"]["gap"] == "one eligible identity"
    assert rows["lead"]["suggested_group"] == "qg-a"
    assert not desk.writes
