"""Place a slot on the bridge its role asks for, and reverse it next apply."""

import json
from unittest.mock import Mock

from control_plane.sandbox import (
    capacity,
    network_zones,
    team,
    vault,
    zone_placement,
)

SLOT = (11002, 18742, 18743)
SECOND = (11003, 18744, 18745)
STACK = "stack"
REQUEST = {
    "network_zones": {"research": {"roles": ["researcher"], "vault": "read-only"}}
}
POLICY = network_zones.parse(REQUEST)


def sandbox(tmp_path, monkeypatch, slots=(SLOT,)):
    """One sandbox with a fake host: its slots, and a `deploy` that records."""
    private = tmp_path / "private"
    directory = private / "team"
    directory.mkdir(parents=True)
    monkeypatch.setattr(team, "slots", lambda _private: list(slots))
    deploy = Mock()
    monkeypatch.setattr(capacity, "deploy", deploy)
    return private, directory, deploy


def agent(role):
    return {
        "metadata": {"campoRole": role},
        "adapterConfig": {"apiBaseUrl": f"http://localhost:{SLOT[1]}"},
    }


def move(tmp_path, directory, role):
    return zone_placement.move(
        tmp_path, directory.parent, tmp_path / STACK, agent(role)
    )


def ledger(directory):
    return json.loads((directory / zone_placement.LEDGER).read_text())


def test_saving_a_request_without_zones_forgets_the_saved_policy(tmp_path, monkeypatch):
    _, directory, _ = sandbox(tmp_path, monkeypatch)
    zone_placement.save_policy(directory, REQUEST)
    assert zone_placement.saved_policy(directory) == POLICY
    zone_placement.save_policy(directory, {"internet_access": True})
    assert not (directory / zone_placement.POLICY).exists()
    assert zone_placement.saved_policy(directory) == {}


def test_move_places_a_research_role_and_records_the_bridge(tmp_path, monkeypatch):
    _, directory, deploy = sandbox(tmp_path, monkeypatch)
    zone_placement.save_policy(directory, REQUEST)
    assert move(tmp_path, directory, "researcher") == team.ZONE_RESEARCH
    assert deploy.call_args.args[0] == directory.parent
    assert deploy.call_args.args[3] == SLOT
    assert deploy.call_args.kwargs["zone"] == team.ZONE_RESEARCH
    # The first render already reads the vault the policy asks for.
    assert deploy.call_args.kwargs["research_vault"] == vault.research_vault(POLICY)
    assert ledger(directory) == {"11002": team.ZONE_RESEARCH}


def test_move_leaves_a_private_role_on_paperclips_bridge(tmp_path, monkeypatch):
    _, directory, deploy = sandbox(tmp_path, monkeypatch)
    zone_placement.save_policy(directory, REQUEST)
    assert move(tmp_path, directory, "engineer") == team.ZONE_PRIVATE
    deploy.assert_not_called()


def test_move_does_nothing_without_a_policy_or_a_ledger(tmp_path, monkeypatch):
    # No policy means no role can select research, so the slot stays put even
    # though the agent carries the role; nothing was ever placed on a bridge.
    _, directory, deploy = sandbox(tmp_path, monkeypatch)
    assert move(tmp_path, directory, "researcher") == team.ZONE_PRIVATE
    deploy.assert_not_called()


def test_move_reverses_a_recorded_slot_whose_role_stops_matching(tmp_path, monkeypatch):
    _, directory, deploy = sandbox(tmp_path, monkeypatch)
    zone_placement.record(directory, SLOT[0], team.ZONE_RESEARCH)
    assert move(tmp_path, directory, "engineer") == team.ZONE_PRIVATE
    assert deploy.call_args.kwargs["zone"] == team.ZONE_PRIVATE
    assert ledger(directory) == {"11002": team.ZONE_PRIVATE}


def test_move_keeps_a_slot_whose_placement_already_matches(tmp_path, monkeypatch):
    _, directory, deploy = sandbox(tmp_path, monkeypatch)
    zone_placement.save_policy(directory, REQUEST)
    zone_placement.record(directory, SLOT[0], team.ZONE_RESEARCH)
    assert move(tmp_path, directory, "researcher") == team.ZONE_RESEARCH
    deploy.assert_not_called()


def test_reconcile_redeploys_every_recorded_slot_once(tmp_path, monkeypatch):
    private, directory, deploy = sandbox(tmp_path, monkeypatch, slots=(SLOT, SECOND))
    zone_placement.save_policy(directory, REQUEST)
    for uid in (SLOT[0], SECOND[0]):
        zone_placement.record(directory, uid, team.ZONE_RESEARCH)
    zone_placement.reconcile(tmp_path, private, tmp_path / STACK)
    assert [call.args[3] for call in deploy.call_args_list] == [SLOT, SECOND]


def test_reconcile_returns_a_slot_the_policy_no_longer_asks_for(tmp_path, monkeypatch):
    private, directory, deploy = sandbox(tmp_path, monkeypatch)
    zone_placement.record(directory, SLOT[0], team.ZONE_RESEARCH)
    zone_placement.reconcile(tmp_path, private, tmp_path / STACK)
    assert deploy.call_args.kwargs["zone"] == team.ZONE_PRIVATE
    assert ledger(directory) == {"11002": team.ZONE_PRIVATE}


def test_reconcile_skips_a_slot_that_left_the_sandbox(tmp_path, monkeypatch):
    private, directory, deploy = sandbox(tmp_path, monkeypatch, slots=())
    zone_placement.record(directory, SLOT[0], team.ZONE_RESEARCH)
    zone_placement.reconcile(tmp_path, private, tmp_path / STACK)
    deploy.assert_not_called()


def test_reconcile_does_nothing_without_a_ledger(tmp_path, monkeypatch):
    private, _directory, deploy = sandbox(tmp_path, monkeypatch)
    zone_placement.reconcile(tmp_path, private, tmp_path / STACK)
    deploy.assert_not_called()
