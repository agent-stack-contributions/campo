"""Exercise the existing board service with synthetic Zulip and Paperclip records."""

import importlib
import json
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from control_plane.sandbox import (
    board,
    board_chat,
    install,
    managed_models,
    organization,
    settings,
    staffing,
    team,
)
from control_plane.sandbox.services import Api
from tests.test_board_discussions import CHANNEL, OPEN, RECIPE, message


def board_setup(tmp_path, monkeypatch):
    api = Api("https://paperclip.example.test")
    peer = {"id": "alex", "name": "Alex", "lifecycleState": "ready"}
    records: dict[str, dict[str, Any]] = {
        "/api/agents/sec": {"id": "sec", "lifecycleState": "ready"},
        "/api/projects/project": {"leadAgentId": "lead"},
        "/api/agents/alex": peer,
        "/api/agents/sam": {"id": "sam", "name": "Sam", "lifecycleState": "ready"},
    }
    monkeypatch.setattr(api, "object", records.__getitem__)
    monkeypatch.setattr(staffing, "hire", lambda *_: {"id": "sec"})
    managed = {"companyId": "company", "projectId": "project"}
    peers = {"design": "alex", "engineering": "sam"}

    monkeypatch.syspath_prepend(str(RECIPE))
    control = importlib.import_module("control")
    governance = importlib.import_module("board_governance")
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
        lambda _, short, *_args: {
            "key": "test",
            "id": ids[short],
            "email": f"{short}@example.test",
        },
    )
    monkeypatch.setattr(board_chat, "channel", lambda *_: CHANNEL)

    directory = tmp_path / "team"
    directory.mkdir()
    settings.atomic_json(
        directory / organization.SEED, {"peers": [{"id": role} for role in peers]}
    )
    settings.atomic_json(directory / "organization-seeded.json", peers)
    settings.atomic_json(directory / team.POLICY, managed)
    (tmp_path / "zulip-password").touch()
    (tmp_path / "hermes.env").write_text("ZULIP_OWNER_EMAIL=owner@example.test")
    monkeypatch.setattr(team, "paperclip_owner", lambda *_: api)
    monkeypatch.setattr(board, "Api", lambda *_: api)
    monkeypatch.setattr(board, "zulip_owner", lambda *_: None)
    monkeypatch.setattr(managed_models, "require_idle", lambda *_: None)
    monkeypatch.setattr(managed_models, "apply_peer", lambda *_: None)
    monkeypatch.setattr(board, "configure_lead", lambda *_: None)
    connections: list[str] = []
    monkeypatch.setattr(
        board, "connect_worker", lambda _, agent, _env: connections.append(agent["id"])
    )
    deployed: list[Path] = []
    monkeypatch.setattr(board, "deploy", lambda *args: deployed.append(args[-1]))
    chat = {"endpoint": "https://chat.example.test", "hostname": "chat.example.test"}

    def setup_board():
        connections.clear()
        board.reconcile({"stack_components": {"zulip": chat}}, tmp_path)
        path = deployed.pop()
        layout = json.loads((path / "board-layout.json").read_text())
        db = control.Control(tmp_path / "board.sqlite", path / "policy.json")
        return governance.Governance(db, layout)

    return setup_board, peer, connections


def test_paused_peer_keeps_open_motion_and_vote_threshold(tmp_path, monkeypatch):
    setup_board, peer, connections = board_setup(tmp_path, monkeypatch)
    store = importlib.import_module("control_store").store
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
    paused = setup_board()
    assert connections == ["sec", "sam"]
    assert paused.approvals_required == gov.approvals_required == 2
    assert paused.layout["standing_heads"] == ["design", "engineering"]
    paused.tally(datetime(2026, 12, 1, 11, tzinfo=UTC))
    assert paused.snapshot()["action"][0]["owner"] == "design"
    peer["lifecycleState"] = "ready"
    assert setup_board().policy == gov.policy
    assert connections == ["sec", "alex", "sam"]


@pytest.mark.parametrize("state", ["terminated", "pausing", "resuming", "verifying"])
def test_board_rejects_unconfirmed_peer_state(state):
    with pytest.raises(RuntimeError, match="Alex must be ready"):
        board.peer_ready({"name": "Alex", "lifecycleState": state})
