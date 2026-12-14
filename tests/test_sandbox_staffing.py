"""One staffing path, identity and role metadata, and role-pool model lookup."""

import json
from unittest.mock import Mock

import pytest

from control_plane.sandbox import (
    board,
    managed_models,
    models,
    organization,
    settings,
    staffing,
)
from tests import dashboard_fixture as dashboard

SPEC = {"identity": "review", "role": "reviewers", "name": "Review", "reports_to": None}


def company(agents):
    """A fake Paperclip: a list of agents plus recorded writes."""
    api = Mock()
    writes = []

    def call(path, body=None, *, method=None):
        if body is None and method is None:
            return agents
        writes.append((path, body, method))
        if path.endswith("/agent-hires"):
            hired = {"id": "new-id", "name": body["name"], "metadata": body["metadata"]}
            agents.append(hired)
            return {"agent": hired}
        return None

    api.call.side_effect = call
    api.object.side_effect = lambda path: next(
        a for a in agents if path == f"/api/agents/{a['id']}"
    )
    api.writes = writes
    return api


def test_retire_revokes_every_live_key_and_reports_how_many():
    agent = {
        "id": "a-1",
        "name": "Review",
        "lifecycleState": "ready",
        "metadata": {"campoIdentity": "review", "campoRole": "reviewers"},
    }
    keys = [
        {"id": "k-1", "revokedAt": None},
        {"id": "k-2", "revokedAt": "2026-12-01T00:00:00Z"},
        {"id": "k-3", "revokedAt": None},
    ]
    api = Mock()
    api.call.side_effect = lambda path, body=None, *, method=None: (
        [agent]
        if path == "/api/companies/c/agents"
        else keys
        if path == "/api/agents/a-1/keys"
        else {}
    )
    api.object.side_effect = lambda path: agent if path == "/api/agents/a-1" else {}
    retirement = staffing.retire(api, "c", "review")
    assert retirement == {"agent": agent, "revoked": 2}
    api.call.assert_any_call("/api/agents/a-1/keys/k-1", method="DELETE")
    api.call.assert_any_call("/api/agents/a-1/keys/k-3", method="DELETE")
    api.call.assert_any_call("/api/agents/a-1/terminate", method="POST")
    api.call.assert_any_call(
        "/api/agents/a-1",
        {
            "metadata": {
                "campoIdentity": None,
                "campoRole": None,
                "campoSeedRole": None,
                "campoRetired": "review",
            }
        },
        method="PATCH",
    )


def test_hire_uses_the_native_hire_endpoint_with_both_markers_and_a_managed_profile():
    api = company([])
    agent = staffing.hire(api, "c", SPEC)
    ((path, body, _),) = api.writes
    assert path == "/api/companies/c/agent-hires"
    assert body["adapterType"] == "hermes_gateway"
    assert body["adapterConfig"] == {
        "managedProfile": True,
        "sessionKeyStrategy": "run",
        "timeoutSec": 14400,
    }
    assert body["metadata"] == {
        "campoIdentity": "review",
        "campoRole": "reviewers",
        # Older revisions find seeded agents by this key; dropping it would
        # make a downgrade seed duplicates.
        "campoSeedRole": "review",
    }
    assert agent["id"] == "new-id"


def test_hire_is_idempotent_by_identity_including_the_legacy_marker():
    api = company(
        [{"id": "a", "name": "Review", "metadata": {"campoSeedRole": "review"}}]
    )
    agent = staffing.hire(api, "c", SPEC)
    assert agent["id"] == "a"
    assert not any(path.endswith("/agent-hires") for path, *_ in api.writes)
    # Backfilled: identity (same value as the legacy key) and role.
    assert agent["metadata"] == {
        "campoSeedRole": "review",
        "campoIdentity": "review",
        "campoRole": "reviewers",
    }
    again = company([agent])
    staffing.hire(again, "c", SPEC)
    assert again.writes == []  # nothing left to change


def test_metadata_writes_merge_and_keep_other_keys():
    row = {
        "id": "a",
        "name": "Review",
        "metadata": {"campoBoardService": True, "campoSeedRole": "review"},
    }
    api = company([row])
    staffing.hire(api, "c", SPEC)
    ((path, body, method),) = api.writes
    assert (path, method) == ("/api/agents/a", "PATCH")
    assert body["metadata"]["campoBoardService"] is True


def test_role_follows_the_request_but_identity_never_changes():
    api = company(
        [
            {
                "id": "a",
                "name": "Review",
                "metadata": {"campoIdentity": "review", "campoRole": "old"},
            }
        ]
    )
    agent = staffing.hire(api, "c", SPEC)
    assert agent["metadata"]["campoRole"] == "reviewers"
    assert agent["metadata"]["campoIdentity"] == "review"


def test_hire_refuses_duplicates_bad_slugs_a_name_clash_and_a_pending_approval():
    twin = {"id": "x", "name": "X", "metadata": {"campoIdentity": "review"}}
    with pytest.raises(RuntimeError, match="more than one agent"):
        staffing.hire(company([twin, twin | {"id": "y", "name": "Y"}]), "c", SPEC)
    for bad in ("Review", "-review", "a" * 64, "re view", ""):
        with pytest.raises(ValueError, match="slug"):
            staffing.hire(company([]), "c", SPEC | {"identity": bad})
    with pytest.raises(ValueError, match="role pool"):
        staffing.hire(company([]), "c", SPEC | {"role": "review"})
    with pytest.raises(RuntimeError, match="name"):
        staffing.hire(
            company([{"id": "z", "name": "REVIEW", "metadata": None}]), "c", SPEC
        )
    waiting = Mock()
    waiting.call.side_effect = lambda path, body=None, **_: (
        [] if body is None else {"agent": {"id": "n", "status": "pending_approval"}}
    )
    with pytest.raises(RuntimeError, match="approval"):
        staffing.hire(waiting, "c", SPEC)


def test_a_hire_records_the_role_pool_model_and_seniority_once():
    api = company([])
    agent = staffing.hire(
        api,
        "c",
        SPEC
        | {
            "role": "engineers",
            "access": "engineer",
            "model": "codex-medium",
            "seniority": "senior",
        },
    )
    ((_, body, _),) = api.writes
    # The native Paperclip role is the role pool's access role, not the pool name.
    assert body["role"] == "engineer"
    assert body["metadata"] == {
        "campoIdentity": "review",
        "campoRole": "engineers",
        "campoSeedRole": "review",
        "campoSeniority": "senior",
        "campoModel": "codex-medium",
    }
    assert agent["metadata"]["campoModel"] == "codex-medium"
    # The model is set once: hiring the same identity again changes nothing.
    staffing.hire(api, "c", SPEC | {"role": "engineers", "access": "engineer"})
    assert len(api.writes) == 1


def test_the_request_does_not_depend_on_who_asks():
    """Paperclip authorizes the caller; the record it writes is the same."""
    operator, agent_actor = company([]), company([])
    spec = SPEC | {"model": "codex-medium"}
    operator_hire = staffing.hire(operator, "c", spec)
    actor_hire = staffing.hire(agent_actor, "c", spec)
    assert operator.writes[0] == agent_actor.writes[0]
    assert operator_hire["metadata"] == actor_hire["metadata"]


def test_unclassified_agents_have_no_identity_or_role():
    agent = {"id": "a", "metadata": {"campoBoardService": True}}
    assert staffing.identity_of(agent) is None
    assert staffing.role_of(agent) is None
    assert staffing.identity_of({"id": "a", "metadata": None}) is None


def test_seeding_and_the_secretary_share_the_hire_function(monkeypatch):
    hire = Mock(return_value={"id": "h"})
    monkeypatch.setattr(staffing, "hire", hire)
    organization.native_peer(Mock(), "c", {"id": "review", "name": "Review"})
    organization.native_peer(
        Mock(), "c", {"id": "docs", "name": "Docs", "role": "writers"}
    )
    roles = [call.args[2].get("role") for call in hire.call_args_list]
    assert roles == ["peer", "writers"]


def test_only_staffing_creates_agents():
    from pathlib import Path

    root = Path(staffing.__file__).parent
    creators = [
        path.name
        for path in root.glob("*.py")
        if '"managedProfile": True' in path.read_text()
    ]
    assert creators == ["staffing.py"]
    assert vars(board)["staffing"] is staffing
    assert vars(organization)["staffing"] is staffing


# --- model lookup: identity, then role pool, then default ---------------------


def managed(agent_id, name, **extra):
    return {
        "id": agent_id,
        "name": name,
        "lifecycleState": "ready",
        "adapterConfig": {
            "managedProfile": True,
            "expectedProfile": f"paperclip-{agent_id}",
            "apiBaseUrl": f"http://127.0.0.1:18642/p/paperclip-{agent_id}",
        },
        **extra,
    }


def team_directory(tmp_path, routes, seeded, roles):
    from control_plane.sandbox import team

    directory = tmp_path / "team"
    directory.mkdir()
    (directory / team.REGISTRY).write_text(
        json.dumps([team.slot_entry((11001, 18642, 18643))])
    )
    (directory / "organization-seeded.json").write_text(json.dumps(seeded))
    (directory / "organization.json").write_text(
        json.dumps({"peers": [{"id": i, "role": r} for i, r in roles.items()]})
    )
    (tmp_path / "model-routes.json").write_text(json.dumps(routes))
    (tmp_path / "model-keys.json").write_text(
        json.dumps({k: k + "-key" for k in routes})
    )
    return directory


def serve(api):
    """Let api.object read back the agents api.call lists."""
    api.object.side_effect = lambda path: next(
        agent for agent in api.call.return_value if path == f"/api/agents/{agent['id']}"
    )


def test_identity_choice_beats_the_role_pool_which_beats_the_default(
    tmp_path, monkeypatch
):
    default, fast, slow = (
        {"name": n, "port": p} for n, p in (("local", 1), ("fast", 2), ("slow", 3))
    )
    directory = team_directory(
        tmp_path,
        {"default": default, "writers": fast, "docs": slow},
        {"docs": "docs-id", "notes": "notes-id", "other": "other-id"},
        {"docs": "writers", "notes": "writers", "other": "ops"},
    )
    agents = [
        managed(
            "docs-id",
            "Docs",
            metadata={"campoIdentity": "docs", "campoRole": "writers"},
        ),
        managed(
            "notes-id",
            "Notes",
            metadata={"campoIdentity": "notes", "campoRole": "writers"},
        ),
        managed(
            "other-id", "Other", metadata={"campoIdentity": "other", "campoRole": "ops"}
        ),
        # A role-pool member nobody seeded is not trusted with an assignment.
        managed(
            "rogue-id", "Rogue", metadata={"campoIdentity": "x", "campoRole": "writers"}
        ),
    ]
    from tests import dashboard_fixture as dashboard

    api = Mock()
    api.call.return_value = agents
    serve(api)
    docker = dashboard.install(monkeypatch, managed_models)
    managed_models.reconcile(directory, {"companyId": "c"}, api, default_changed=False)
    used = {
        payload["profile"]: payload["config"]["model"]["default"]
        for payload in dashboard.writes(docker)
    }
    assert used == {"paperclip-docs-id": "slow", "paperclip-notes-id": "fast"}
    # The identity marker is already complete: reconcile reads, it does not write.
    assert all(call.kwargs.get("method") != "PATCH" for call in api.call.call_args_list)


def test_reconcile_backfills_agents_seeded_before_identity_metadata(
    tmp_path, monkeypatch
):
    directory = team_directory(
        tmp_path,
        {"default": {"name": "l", "port": 1}},
        {"docs": "docs-id"},
        {"docs": "writers"},
    )
    legacy = managed(
        "docs-id",
        "Docs",
        metadata={"campoSeedRole": "docs", "campoBoardService": True},
    )
    api = Mock()
    api.call.return_value = [legacy]
    api.object.return_value = legacy
    dashboard.install(monkeypatch, managed_models)
    managed_models.reconcile(directory, {"companyId": "c"}, api, default_changed=False)
    patch = next(
        c for c in api.call.call_args_list if c.kwargs.get("method") == "PATCH"
    )
    assert patch.args[0] == "/api/agents/docs-id"
    assert patch.args[1]["metadata"] == {
        "campoSeedRole": "docs",
        "campoBoardService": True,
        "campoIdentity": "docs",
        "campoRole": "writers",
    }


# --- YAML validation ------------------------------------------------------------


def config(tmp_path, agent_models, peers=None, board_on=False):
    text = {
        "revision": "a" * 40,
        "models": {"m": {"name": "m", "port": 4000}, "n": {"name": "n", "port": 4001}},
        "default_model": "m",
        "agent_models": agent_models,
        "organization": {
            "lead_instructions": "Coordinate.",
            "peers": peers
            or [
                {
                    "id": "docs",
                    "name": "Docs",
                    "instructions": "Write.",
                    "can_hire": False,
                    "role": "writers",
                },
                {"id": "qa", "name": "QA", "instructions": "Check.", "can_hire": False},
            ],
        },
    }
    if board_on:
        text["board"] = True
    path = tmp_path / "sandbox.yaml"
    path.write_text(json.dumps(text))
    return settings.load(path, default_revision=lambda: "a" * 40)


def test_agent_models_accept_identities_and_declared_role_pools(tmp_path):
    loaded = config(tmp_path, {"docs": "n", "writers": "n", "peer": "n", "lead": "n"})
    assert set(loaded["agent_models"]) == {"docs", "writers", "peer", "lead"}
    assert (
        settings.applied(loaded)["agent_models"].keys() == loaded["agent_models"].keys()
    )
    assert "secretary" not in config(tmp_path, {}).get("agent_models", {})
    assert config(tmp_path, {"secretary": "n"}, board_on=True)["agent_models"]


def test_unknown_agent_model_keys_are_still_refused(tmp_path):
    with pytest.raises(ValueError, match="agent_models"):
        config(tmp_path, {"ghosts": "n"})
    with pytest.raises(ValueError, match="agent_models"):
        config(tmp_path, {"secretary": "n"})  # no board, no Secretary pool


def test_an_identity_cannot_share_a_role_pool_name(tmp_path):
    peers = [
        {"id": "writers", "name": "W", "instructions": "x", "can_hire": False},
        {
            "id": "docs",
            "name": "D",
            "instructions": "x",
            "can_hire": False,
            "role": "writers",
        },
    ]
    with pytest.raises(ValueError, match="cannot equal a role pool"):
        config(tmp_path, {}, peers=peers)
    peers = [{"id": "peer", "name": "P", "instructions": "x", "can_hire": False}]
    with pytest.raises(ValueError, match="cannot equal a role pool"):
        config(tmp_path, {}, peers=peers)
    bad_role = [
        {
            "id": "a",
            "name": "A",
            "instructions": "x",
            "can_hire": False,
            "role": "Bad Role",
        }
    ]
    with pytest.raises(ValueError, match="role"):
        config(tmp_path, {}, peers=bad_role)
    assert models.SECRETARY == "board-secretary"


def test_retire_refusal_keeps_keys_and_metadata_intact():
    agent = {
        "id": "a1",
        "name": "Ada",
        "lifecycleState": "ready",
        "metadata": {"campoIdentity": "ada", "campoRole": "engineering"},
    }
    calls: list[tuple[str, str]] = []

    def handle(path, body=None, method=None):
        verb = method or ("POST" if body is not None else "GET")
        calls.append((verb, path))
        if path == "/api/companies/c/agents":
            return [agent]
        if path == "/api/agents/a1/keys":
            return [{"id": "k1", "revokedAt": None}]
        if path == "/api/agents/a1/terminate":
            raise RuntimeError("Agent still has a live run.")
        raise AssertionError(f"Unexpected call after terminate refusal: {verb} {path}")

    api = Mock()
    api.call.side_effect = handle
    with pytest.raises(RuntimeError, match="live run"):
        staffing.retire(api, "c", "ada")
    assert calls == [
        ("GET", "/api/companies/c/agents"),
        ("GET", "/api/agents/a1/keys"),
        ("POST", "/api/agents/a1/terminate"),
    ]
