"""Lead enroll must guard the final git-config write with team rollback."""

import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from control_plane.sandbox import lead_access
from tests.test_forgejo_agent_access import service as forge_service  # noqa: F401 -- pytest fixture
from tests.test_forgejo_agent_access_v2 import v2_union_reconciler


def test_lead_enroll_final_git_config_failure_rolls_back_teams(
    tmp_path,
    monkeypatch,
    forge_service,  # noqa: F811
):
    # Review 790: the final docker git-config write is a post_sync
    # effect, so its failure must roll the patched teams back instead
    # of leaving them at UNITS with a stored token.
    fixture, updated = v2_union_reconciler(forge_service)
    fixture.team_units["3"] = {"repo.code": "write", "repo.pulls": "write"}
    fixture.team_units["4"] = {"repo.code": "read", "repo.pulls": "write"}
    original = {team_id: dict(units) for team_id, units in fixture.team_units.items()}
    directory = tmp_path / "team"
    directory.mkdir()
    env: dict[str, str] = {}

    def fake_profile_env(value=None):
        if value is None:
            return json.dumps(env.get("CAMPO_FORGEJO_TOKEN"))
        env["CAMPO_FORGEJO_TOKEN"] = value
        return ""

    def failing_docker(*args, **_kwargs):
        if lead_access.GIT_CONFIG in args:
            raise RuntimeError("final git-config write failed")
        return ""

    monkeypatch.setattr(
        lead_access,
        "grant",
        lambda *_a, **_k: SimpleNamespace(
            version=2,
            grants={
                "fixture-org/project": "developer",
                "fixture-org/second": "reviewer",
            },
            agent="lead",
        ),
    )
    monkeypatch.setattr(lead_access, "reconciler_for", lambda *_a, **_k: updated)
    monkeypatch.setattr(lead_access, "profile_env", fake_profile_env)
    monkeypatch.setattr(lead_access, "container", lambda *_a: "lead")
    monkeypatch.setattr(lead_access, "docker", failing_docker)
    forge = Mock(origin="http://127.0.0.1:3000")

    with pytest.raises(RuntimeError, match="final git-config write failed"):
        lead_access.enroll(directory, forge, "project")
    assert fixture.team_patches  # teams were patched, then rolled back
    assert fixture.team_units == original

    monkeypatch.setattr(lead_access, "docker", lambda *_a, **_k: "")
    lead_access.enroll(directory, forge, "project")
    assert all(
        fixture.team_units[team_id].get("repo.actions") == "read"
        for team_id in ("1", "2", "3", "4")
    )
