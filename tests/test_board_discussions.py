"""Exercise the existing board service with synthetic Zulip and Paperclip records."""

import importlib
import json
import ssl
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from control_plane.sandbox import board, board_chat, install, settings, staffing, team
from control_plane.sandbox.services import Api
from tests.test_sandbox_model_selection import managed_agent

RECIPE = Path(__file__).resolve().parents[1] / "components/governance/board"
CHANNEL = 14
TOPIC = "Shared project principles"
OPEN = (
    "Convene board\nTitle: Project principles\n\nCompare two ways to start the project."
)


def test_paused_peer_keeps_open_motion_and_vote_threshold(tmp_path, monkeypatch):
    api = Api("https://paperclip.example.test")
    peer = {"name": "Alex", "lifecycleState": "ready"}
    records: dict[str, dict[str, Any]] = {
        "/api/agents/sec": {"id": "sec", "lifecycleState": "ready"},
        "/api/projects/project": {"leadAgentId": "lead"},
        "/api/agents/alex": peer,
        "/api/agents/sam": {"name": "Sam", "lifecycleState": "ready"},
    }
    monkeypatch.setattr(api, "object", records.__getitem__)
    monkeypatch.setattr(staffing, "hire", lambda *_: {"id": "sec"})
    managed = {"companyId": "company", "projectId": "project"}
    peers = {"design": "alex", "engineering": "sam"}

    monkeypatch.syspath_prepend(str(RECIPE))
    control = importlib.import_module("control")
    governance = importlib.import_module("board_governance")
    store = importlib.import_module("control_store").store
    monkeypatch.setattr(install, "PRIVATE", tmp_path)
    cert = tmp_path / "zulip.crt"
    cert.touch()
    records["/api/v1/users/me"] = {"user_id": 1}
    ids = {
        "campo": 2,
        "campo-design": 3,
        "campo-engineering": 4,
        "campo-board-secretary": 5,
        "campo-board": 6,
    }
    monkeypatch.setattr(
        board_chat,
        "bot",
        lambda _, short, *_args: {"id": ids[short], "email": f"{short}@example.test"},
    )
    monkeypatch.setattr(board_chat, "channel", lambda *_: CHANNEL)

    def setup_board():
        actors = board.roster(api, managed, peers)
        layout, _ = board.chat_roster(api, cert, actors, "chat.example.test")
        path = board.stage_inputs(layout, "fixture", actors)
        db = control.Control(tmp_path / "board.sqlite", path / "policy.json")
        return governance.Governance(db, layout)

    gov = setup_board()
    gov.ingest(message(10, 1, OPEN))
    motion = gov.ingest(message(11, 3, "Call board vote\nMotion: Start an experiment"))
    motion.update(owner="design", route="delegate")
    with closing(gov.control.connect()) as db, db:
        store(db, "board-motion", motion["id"], motion)
        store(db, "board-publication", motion["id"] + ":voting", 12)
    for sender in (3, 4):
        gov.ingest(
            message(20 + sender, sender, "Vote approve", topic=motion["vote_topic"])
        )
    peer["lifecycleState"] = "paused"
    assert not board.peer_ready(peer)
    paused = setup_board()
    assert paused.approvals_required == gov.approvals_required == 2
    assert paused.layout["standing_heads"] == ["design", "engineering"]
    paused.tally(datetime(2026, 12, 1, 11, tzinfo=UTC))
    assert paused.snapshot()["action"][0]["owner"] == "design"
    peer["lifecycleState"] = "ready"
    assert board.peer_ready(peer)
    assert setup_board().policy == gov.policy


@pytest.mark.parametrize("state", ["terminated", "pausing", "resuming", "verifying"])
def test_board_rejects_unconfirmed_peer_state(state):
    with pytest.raises(RuntimeError, match="Alex must be ready"):
        board.peer_ready({"name": "Alex", "lifecycleState": state})


@pytest.mark.parametrize(
    ("origin", "expected_port"),
    [("https://chat.example.test", 443), ("https://chat.example.test:50443", 50443)],
)
def test_board_layout_uses_https_port(origin, expected_port, monkeypatch):
    zulip = Api(origin)
    monkeypatch.setattr(zulip, "object", lambda _route: {"user_id": 1})
    ids = {"campo": 2, "campo-board-secretary": 3, "campo-board": 4}
    monkeypatch.setattr(
        board_chat,
        "bot",
        lambda _api, short, _name, _cert: {
            "id": ids[short],
            "email": f"{short}@example.test",
        },
    )
    monkeypatch.setattr(board_chat, "channel", lambda _api, _ids: CHANNEL)
    actors = {
        "chair": {"name": "Chair", "kind": "chair"},
        board.LEAD: {"name": "Lead", "kind": "chief"},
        board.SECRETARY: {"name": "Secretary", "kind": "secretary"},
    }

    layout, _ = board.chat_roster(
        zulip, Path("fixture.pem"), actors, "chat.example.test"
    )

    assert layout["tls_host"] == "chat.example.test"
    assert layout["lan_port"] == expected_port


def test_board_reconnects_a_worker_whose_settings_did_not_change(tmp_path, monkeypatch):
    directory = tmp_path / "team"
    directory.mkdir()
    slot = (11001, 18642, 18643)
    settings.atomic_json(directory / team.REGISTRY, [team.slot_entry(slot)])
    agent = managed_agent("fixture-agent", "Head")
    environment = {"ZULIP_SITE": "https://chat.example.test"}
    starts = []
    monkeypatch.setattr(board_chat, "worker", lambda *_args: starts.append(agent["id"]))
    monkeypatch.setattr(board_chat, "connected", lambda *_args: True)

    board.connect_worker(directory, agent, environment)
    board.connect_worker(directory, agent, environment)
    assert starts == [agent["id"]]

    monkeypatch.setattr(board_chat, "connected", lambda *_args: False)
    board.connect_worker(directory, agent, environment)
    assert starts == [agent["id"], agent["id"]]


def test_board_profiles_use_quiet_zulip_defaults_and_home_channel():
    env = board_chat.profile_env(
        {"email": "eng@example.test", "key": "token"},
        "https://chat.example.test:8443",
        "owner@example.test,eng@example.test",
        home_channel=CHANNEL,
    )
    assert env["ZULIP_HOME_CHANNEL"] == str(CHANNEL)
    assert "ZULIP_HOME_CHANNEL" not in board_chat.profile_env(
        {"email": "eng@example.test", "key": "token"},
        "https://chat.example.test:8443",
        "owner@example.test",
    )

    configuration: dict[str, Any] = {"plugins": {"enabled": ["claude-egress"]}}
    board_chat.apply_zulip_config(configuration)
    assert configuration["plugins"]["enabled"] == ["claude-egress", "zulip"]
    assert configuration["gateway"]["platforms"]["zulip"] == {
        "enabled": True,
        "gateway_restart_notification": False,
    }
    assert (
        configuration["display"]["platforms"]["zulip"] == board_chat.QUIET_ZULIP_DISPLAY
    )
    assert configuration["display"]["platforms"]["zulip"]["tool_progress"] == "off"
    assert (
        configuration["display"]["platforms"]["zulip"]["interim_assistant_messages"]
        is False
    )


def test_configure_lead_applies_quiet_zulip_settings_and_is_idempotent(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(install, "PRIVATE", tmp_path)
    (tmp_path / "hermes.env").write_text("ZULIP_SITE=https://chat.example.test\n")
    inventory: dict[str, Any] = {
        "stack_components": {
            "hermes": {
                "roles": [
                    {
                        "profile": "campo-agent",
                        "configuration": {
                            "plugins": {"enabled": ["zulip"]},
                            "gateway": {"platforms": {"zulip": {"enabled": True}}},
                        },
                    }
                ]
            }
        },
        "stack_sensitive": {"hermes": {}},
    }
    plays: list[dict[str, Any]] = []
    saved: list[Path] = []
    monkeypatch.setattr(install, "play", lambda scoped, **_kwargs: plays.append(scoped))
    monkeypatch.setattr(
        install, "save_inventory", lambda _inv, path: saved.append(path)
    )

    board.configure_lead(
        inventory, tmp_path / "tools", "a@example.test,b@example.test", home_channel=14
    )
    assert len(plays) == 1
    assert len(saved) == 1
    env_text = (tmp_path / "hermes.env").read_text()
    assert "ZULIP_HOME_CHANNEL=14\n" in env_text
    role_config = inventory["stack_components"]["hermes"]["roles"][0]["configuration"]
    assert (
        role_config["display"]["platforms"]["zulip"] == board_chat.QUIET_ZULIP_DISPLAY
    )
    assert (
        role_config["gateway"]["platforms"]["zulip"]["gateway_restart_notification"]
        is False
    )

    # Applying the same settings a second time is a no-op.
    board.configure_lead(
        inventory, tmp_path / "tools", "a@example.test,b@example.test", home_channel=14
    )
    assert len(plays) == 1


@pytest.mark.parametrize(
    "minutes_header",
    ["Board minutes", "**Board minutes**", "## Board minutes", "Board minutes:"],
)
def test_board_minutes_accepts_decorated_headers_from_secretary(
    service, minutes_header
):
    zulip, _ = service
    ingest = zulip.governance.ingest
    ingest(message(300, 1, OPEN))
    with pytest.raises(ValueError, match="minutes must come from the secretary"):
        ingest(message(301, 2, f"{minutes_header}\nNot from secretary."))
    recorded = ingest(message(302, 5, f"{minutes_header}\nAgreed summary."))
    assert recorded["minutes_message"] == 302
    assert recorded["minutes"] == "Agreed summary."


@pytest.fixture
def service(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(RECIPE))
    control = importlib.import_module("control")
    modules = importlib.import_module("board_zulip")
    bridge = importlib.import_module("bridge")
    policy_path = tmp_path / "policy.json"
    policy_path.write_text(
        json.dumps(
            {
                "actors": {
                    "chair": {"kind": "chair", "name": "Chair"},
                    "lead": {"kind": "chief", "name": "Lead"},
                    "engineering": {
                        "kind": "head",
                        "name": "Engineering",
                        "paperclip_agent_id": "00000000-0000-4000-8000-000000000003",
                    },
                    "product": {"kind": "head", "name": "Product"},
                    "secretary": {"kind": "secretary", "name": "Secretary"},
                },
                "department_hosts": {},
            }
        )
    )
    layout = {
        "timezone": "UTC",
        "runner_actor": "lead",
        "meeting_lead": "lead",
        "email": "board@example.test",
        "secretary_id": 6,
        "meeting_secretary_id": 5,
        "channel": CHANNEL,
        "web_url": "https://chat.example.test",
        "standing_heads": ["engineering", "product"],
        "accounts": {
            "1": "chair",
            "2": "lead",
            "3": "engineering",
            "4": "product",
            "5": "secretary",
        },
    }
    db = control.Control(tmp_path / "board.sqlite", policy_path)
    monkeypatch.setattr(ssl, "create_default_context", lambda **_kwargs: None)
    zulip = modules.ZulipAuthority(db, layout, "", "", "https://work.example.test")
    paperclip = bridge.Board(
        db,
        "00000000-0000-4000-8000-000000000001",
        "00000000-0000-4000-8000-000000000002",
        "",
        "https://work.example.test",
    )
    return zulip, paperclip


def message(number, sender, content, *, topic=TOPIC):
    return {
        "id": number,
        "sender_id": sender,
        "content": content,
        "stream_id": CHANNEL,
        "type": "stream",
        "subject": topic,
        "timestamp": datetime(2026, 12, 1, 10, tzinfo=UTC).timestamp(),
    }


def test_board_rejects_oversized_text_without_truncating_it(service):
    zulip, _ = service
    ingest = zulip.governance.ingest
    brief = "x" * 4000
    minutes = "y" * 8000
    opening = "Convene board\nTitle: Project principles\n\n"
    with pytest.raises(ValueError, match="invalid shared text length"):
        ingest(message(100, 1, opening + brief + "x"))
    assert ingest(message(101, 1, opening + brief))["brief"] == brief

    with pytest.raises(ValueError, match="invalid shared text length"):
        ingest(message(102, 5, "Board minutes\n" + minutes + "y"))
    assert ingest(message(103, 5, "Board minutes\n" + minutes))["minutes"] == minutes


def test_discussion_without_vote_persists_minutes_and_delivers_one_assigned_ticket(
    service, monkeypatch
):
    zulip, paperclip = service
    paperclip.meeting_parent = "00000000-0000-4000-8000-000000000004"
    dispatched = []
    issues: list[dict[str, Any]] = []

    def post(channel, topic, content):
        dispatched.append((channel, topic, content))
        return 200 + len(dispatched)

    def issue_api(_route, method, body):
        assert method == "POST"
        assert body["parentId"] == paperclip.meeting_parent
        assert "projectId" not in body
        issue = dict(body, identifier="TEAM-1", projectId=paperclip.project)
        if issues:
            assert issues[0]["idempotencyKey"] == issue["idempotencyKey"]
            return issues[0]
        issues.append(issue)
        return issue

    monkeypatch.setattr(zulip, "post", post)
    monkeypatch.setattr(paperclip, "api", issue_api)
    ingest = zulip.governance.ingest
    opened = ingest(message(100, 1, OPEN))
    assert ingest(message(100, 1, OPEN)) == opened
    zulip.publish()
    zulip.publish()
    assert len(dispatched) == 1
    assert "@**Lead|2**" in dispatched[0][2]
    with pytest.raises(ValueError, match="only the chair or lead can close"):
        ingest(message(101, 3, "Close board"))
    with pytest.raises(ValueError, match="ask the secretary for minutes"):
        ingest(message(102, 2, "Close board"))
    with pytest.raises(ValueError, match="minutes must come from the secretary"):
        ingest(message(103, 2, "Board minutes\nFalse summary."))
    minutes = ingest(message(104, 5, "Board minutes\nAgreement on a small experiment."))
    assert minutes["minutes_message"] == 104
    assert minutes["minutes"] == "Agreement on a small experiment."
    close = message(
        105,
        2,
        "Close board\nFollow-up: Draft the concept\nAssign to: engineering\n"
        "Description: Draft the agreed concept for review.",
    )
    assert ingest(close)["state"] == "closed"
    assert ingest(close)["state"] == "closed"
    zulip.publish()
    assert len(dispatched) == 1
    assert paperclip.flush() == {"commitment-meeting-meeting-100": "TEAM-1"}
    # Reconcile a lost local acknowledgement against the native Paperclip issue.
    with closing(paperclip.control.connect()) as db, db:
        db.execute("UPDATE outbox SET delivered=NULL")
    assert paperclip.flush() == {"commitment-meeting-meeting-100": "TEAM-1"}
    zulip.publish()
    zulip.publish()
    assert len(issues) == 1
    assert len(dispatched) == 2
    assert issues[0]["assigneeAgentId"] == "00000000-0000-4000-8000-000000000003"
    assert "/near/104" in issues[0]["description"]
    assert "TEAM-1" in dispatched[-1][2]


def test_optional_vote_uses_existing_ballots_and_leaves_the_meeting_open(
    service, monkeypatch
):
    zulip, _ = service
    monkeypatch.setattr(zulip, "post", lambda *_args: 100)
    ingest = zulip.governance.ingest
    ingest(message(10, 2, OPEN))
    motion = ingest(
        message(11, 3, "Call board vote\nMotion: Start with a small experiment")
    )
    assert motion["state"] == "voting"
    zulip.publish()
    topic = motion["vote_topic"]
    ingest(message(101, 5, "Board minutes\nThe heads proposed a small experiment."))
    with pytest.raises(ValueError, match="a vote is still open"):
        ingest(message(102, 2, "Close board"))
    with pytest.raises(ValueError, match="standing board seat"):
        ingest(message(103, 2, "Vote approve", topic=topic))
    ingest(message(104, 3, "Vote approve", topic=topic))
    ingest(message(105, 4, "Vote approve", topic=topic))
    zulip.governance.tally(datetime(2026, 12, 1, 11, tzinfo=UTC))
    current = zulip.governance.snapshot()
    assert current["motion"][0]["state"] == "approved"
    assert current["session"][0]["state"] == "open"
    assert not current["action"]
    assert ingest(message(106, 1, "Close board"))["state"] == "closed"


def test_board_governance_playbook_path_and_sources_exist(tmp_path, monkeypatch):
    import subprocess

    import yaml

    playbook = install.ROOT / "components/governance/board/deploy/board-governance.yml"
    assert playbook.is_file()
    plays = yaml.safe_load(playbook.read_text())
    prefix = "{{ playbook_dir }}/"
    checked = []
    for task in plays[0]["tasks"]:
        copy = task.get("ansible.builtin.copy")
        if not copy:
            continue
        src = str(copy.get("src", ""))
        if not src.startswith(prefix):
            continue
        rel = src[len(prefix) :]
        for item in task.get("loop", [None]):
            resolved = (
                playbook.parent
                / (rel.replace("{{ item }}", str(item)) if item else rel)
            ).resolve()
            assert resolved.is_file(), f"Missing copy source: {resolved}"
            checked.append(resolved.name)
    assert "board_governance.py" in checked
    assert {
        path.name
        for path in (install.ROOT / "components/governance/board").glob("*.py")
    } <= set(checked)
    assert "agent-organization-control.service" in checked

    invoked = []
    monkeypatch.setattr(install, "PRIVATE", tmp_path)
    monkeypatch.setattr(install, "RECIPE_LOG", tmp_path / "recipe.log")
    monkeypatch.setattr(install, "save_inventory", lambda *_a, **_kw: None)
    monkeypatch.setattr(subprocess, "run", lambda cmd, **_kw: invoked.append(cmd))
    install.play(
        {"stack_components": {}},
        "components/governance/board/deploy/board-governance.yml",
        tools=tmp_path,
        inventory=tmp_path / "inv.json",
    )
    install.play(
        {"stack_components": {}},
        "deploy",
        tools=tmp_path,
        inventory=tmp_path / "inv.json",
    )
    assert invoked[0][-1] == "components/governance/board/deploy/board-governance.yml"
    assert invoked[1][-1] == "deploy/playbooks/deploy.yml"
