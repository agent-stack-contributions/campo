"""Apply-time grant refusal tests for the Forgejo agent-access reconciler."""

import pytest

from tests.test_forgejo_agent_access import (
    REVIEWER,
    Refusal,
    reconciler,
    service,  # noqa: F401 -- pytest fixture
)


@pytest.mark.parametrize(
    "excess",
    [
        {"repo.code": "write", "repo.pulls": "write", "repo.actions": "write"},
        {
            "repo.code": "read",
            "repo.pulls": "write",
            "repo.actions": "read",
            "repo.admin": "read",
        },
        {"repo.code": "write", "repo.pulls": "write", "repo.actions": "read"},
    ],
)
def test_apply_refuses_team_granting_more_than_units(service, excess):  # noqa: F811
    fixture, _ = service
    # Reviewer team (2) with more than UNITS["reviewer"] allows.
    fixture.team_units["2"] = dict(excess)
    rev = reconciler(service, REVIEWER, "reviewer")
    with pytest.raises(Refusal, match="approved repository"):
        rev.enroll()
    # No downgrade was attempted and no side effects followed.
    assert fixture.team_patches == []
    assert fixture.team_units["2"] == excess
    assert not fixture.accounts
    assert not fixture.members
    assert not fixture.tokens


def test_check_teams_still_refuses_pre_repair_units(service):  # noqa: F811
    fixture, _ = service
    dev = reconciler(service)
    # The read-only --check path must not repair: missing repo.actions refuses.
    with pytest.raises(Refusal, match="approved repository"):
        dev.check_team()
    assert fixture.team_patches == []
