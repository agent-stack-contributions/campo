"""Configure, enroll, configure: repository_team() must accept the teams
sync_teams() repairs, using the same UNITS definition."""

from typing import Any

import pytest

from control_plane.git_access import agent_access
from control_plane.sandbox import team
from control_plane.sandbox.services import Api
from tests.test_forgejo_agent_access import REVIEWER, reconciler, service  # noqa: F401 -- pytest fixture

UNITS = agent_access.tokens.UNITS


class FakeApi(Api):
    """Minimal Api double for repository_team(): existing teams only."""

    def __init__(self, rows):
        self.rows = rows  # Skip Api.__init__: no HTTP origin is used.  # name -> row dict, mutated by the test
        self.created = []

    def call(
        self,
        path: str,
        body: dict[str, Any] | None = None,
        *,
        method: str | None = None,
        form: bool = False,
    ) -> Any:
        if path.endswith("/teams") and body is None:
            return [dict(row) for row in self.rows.values()]
        if path.endswith("/teams") and body is not None:
            row = {**body, "id": len(self.rows) + 1}
            self.rows[body["name"]] = row
            self.created.append(row)
            return row
        if path.endswith("/repos") and method is None:
            return [{"full_name": f"{team.ORGANIZATION}/project", "private": True}]
        if method == "PUT" and "/repos/" in path:
            return {}
        raise AssertionError(path)


def _row(name, permission, units_map):
    return {
        "id": 1,
        "name": name,
        "permission": permission,
        "units_map": dict(units_map),
        "includes_all_repositories": False,
        "can_create_org_repo": False,
    }


def test_new_team_is_created_without_repo_actions():
    # Creation uses the two pre-repo.actions units only, so the requested
    # permission (repo.code) is also the lowest unit and Forgejo cannot
    # derive "read" for a developer team. enroll then adds repo.actions.
    api = FakeApi({})
    assert team.repository_team(api, "project", "developer") == 1
    (created,) = api.created
    legacy = {
        key: level for key, level in UNITS["developer"].items() if key != "repo.actions"
    }
    assert created["units_map"] == legacy
    assert created["units"] == list(legacy)
    assert created["permission"] == "write"


def test_legacy_and_repaired_teams_accepted_excess_refused():
    for role, code in (("developer", "write"), ("reviewer", "read")):
        legacy = {
            key: level for key, level in UNITS[role].items() if key != "repo.actions"
        }
        api = FakeApi({f"project-{role}": _row(f"project-{role}", code, legacy)})
        assert team.repository_team(api, "project", role) == 1
        # What sync_teams() leaves behind.
        api.rows[f"project-{role}"]["units_map"] = dict(UNITS[role])
        assert team.repository_team(api, "project", role) == 1
        # Excess: higher level, unlisted unit, missing unit, wrong permission.
        for bad in (
            {**UNITS[role], "repo.actions": "write"},
            {**UNITS[role], "repo.issues": "read"},
            {k: v for k, v in UNITS[role].items() if k != "repo.pulls"},
        ):
            api.rows[f"project-{role}"]["units_map"] = bad
            with pytest.raises(RuntimeError, match="different permissions"):
                team.repository_team(api, "project", role)
        api.rows[f"project-{role}"]["units_map"] = dict(UNITS[role])
        api.rows[f"project-{role}"]["permission"] = "admin"
        with pytest.raises(RuntimeError, match="different permissions"):
            team.repository_team(api, "project", role)


class _FixtureTeamApi(Api):
    """Adapt the synthetic Fixture's team state to team.Api's call shape."""

    def __init__(self, fixture):
        self.fixture = fixture  # Skip Api.__init__: no HTTP origin is used.

    def call(
        self,
        path: str,
        body: dict[str, Any] | None = None,
        *,
        method: str | None = None,
        form: bool = False,
    ) -> Any:
        if path.endswith("/orgs/campo-team/teams") and body is None:
            rows = []
            for team_id, (_repo, permission) in sorted(
                self.fixture.teams.items(), key=lambda item: int(item[0])
            ):
                role = "developer" if team_id == "1" else "reviewer"
                rows.append(
                    {
                        "id": int(team_id),
                        "name": f"project-{role}",
                        "permission": permission,
                        "units_map": dict(self.fixture.team_units[team_id]),
                        "includes_all_repositories": False,
                        "can_create_org_repo": False,
                    }
                )
            return rows
        if path.endswith("/repos") and method is None:
            return [{"full_name": f"{team.ORGANIZATION}/project", "private": True}]
        if method == "PUT" and "/repos/" in path:
            return {}
        raise AssertionError(path)


def test_configure_enroll_configure(service):  # noqa: F811 -- pytest fixture
    fixture, _ = service
    api = _FixtureTeamApi(fixture)
    # First configure: pre-repo.actions teams, as they stood before apply.
    assert team.repository_team(api, "project", "developer") == 1
    assert team.repository_team(api, "project", "reviewer") == 2
    dev = reconciler(service)
    rev = reconciler(service, agent=REVIEWER, role="reviewer")
    dev.enroll()
    rev.enroll()
    assert fixture.team_units["1"] == UNITS["developer"]
    assert fixture.team_units["2"] == UNITS["reviewer"]
    # Second configure (next upgrade / forge add): repaired teams must pass.
    assert team.repository_team(api, "project", "developer") == 1
    assert team.repository_team(api, "project", "reviewer") == 2
    # Excess on a repaired team still refuses.
    fixture.team_units["1"] = {**UNITS["developer"], "repo.actions": "write"}
    with pytest.raises(RuntimeError, match="different permissions"):
        team.repository_team(api, "project", "developer")
