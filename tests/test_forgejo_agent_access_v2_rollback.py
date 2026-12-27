"""Rollback and post-sync recovery tests for Forgejo agent-access v2."""

import http.client

import pytest

from tests.test_forgejo_agent_access import KEY, Api, Refusal
from tests.test_forgejo_agent_access import service as forge_service  # noqa: F401 -- pytest fixture
from tests.test_forgejo_agent_access_v2 import v2_union_reconciler


def test_v2_unconfirmed_rollback_patch_is_reported(forge_service):  # noqa: F811
    # Review 729 finding 3: team 2 fails, team 1's rollback PATCH returns
    # 200 without applying. The read-back must catch it and the refusal
    # must say rollback could not be confirmed.
    fixture, updated = v2_union_reconciler(forge_service)
    fixture.patch_fail_teams = {"2"}
    fixture.noop_patch_attempts = {("1", 2)}
    with pytest.raises(Refusal, match="rollback could not be confirmed"):
        updated.enroll()
    assert fixture.team_units["1"]["repo.actions"] == "read"  # not restored
    assert fixture.team_units["2"] == {"repo.code": "read", "repo.pulls": "write"}
    assert not fixture.accounts


def test_v2_failed_after_commit_patch_rolls_back_and_retry_converges(forge_service):  # noqa: F811
    # Review 730 finding 1: team 2's PATCH applies but returns 503. The
    # ambiguous failure must still roll team 2 (and team 1) back, and a
    # retry must converge.
    fixture, updated = v2_union_reconciler(forge_service)
    original = {
        team: dict(fixture.team_units.get(team, {})) for team in ("1", "2", "3", "4")
    }
    fixture.fail_after_commit_teams = {"2"}
    with pytest.raises(Refusal, match="503"):
        updated.enroll()
    assert {team: fixture.team_units.get(team, {}) for team in original} == original
    assert not fixture.accounts
    fixture.fail_after_commit_teams = set()
    updated.enroll()
    assert all(
        fixture.team_units[team].get("repo.actions") == "read" for team in original
    )


def test_v2_rollback_concurrent_after_patch_is_unconfirmed(forge_service):  # noqa: F811
    # Review 730 finding 2: an excess grant lands after team 1's rollback
    # PATCH but before its read-back. Rollback must not claim success;
    # the concurrent value is preserved and the refusal says so.
    fixture, updated = v2_union_reconciler(forge_service)
    fixture.patch_fail_teams = {"2"}
    excess = {
        "repo.code": "write",
        "repo.pulls": "write",
        "repo.actions": "read",
        "repo.admin": "read",
    }
    # Attempt 1 is the apply PATCH; attempt 2 is the rollback restore.
    fixture.inject_after_patch_attempts = {("1", 2): excess}
    with pytest.raises(Refusal, match="rollback could not be confirmed"):
        updated.enroll()
    assert fixture.team_units["1"] == excess
    assert fixture.team_units["2"] == {"repo.code": "read", "repo.pulls": "write"}
    assert not fixture.accounts


def test_v2_post_sync_account_failure_rolls_back_patched_teams(forge_service):  # noqa: F811
    # Review 730 finding 3: account authentication fails after sync.
    # Pre-sync validation only sees a missing account here, so the
    # post-sync rollback guard must restore the patched teams.
    fixture, updated = v2_union_reconciler(forge_service)
    original = {
        team: dict(fixture.team_units.get(team, {})) for team in ("1", "2", "3", "4")
    }
    fixture.fail_account_auth = True
    with pytest.raises(Refusal, match="401"):
        updated.enroll()
    assert {team: fixture.team_units.get(team, {}) for team in original} == original
    fixture.fail_account_auth = False
    updated.enroll()
    assert all(
        fixture.team_units[team].get("repo.actions") == "read" for team in original
    )


def test_v2_post_sync_store_failure_rolls_back_patched_teams(forge_service):  # noqa: F811
    # A non-Refusal failure after sync (credential store) must also not
    # leave a partial apply behind.
    fixture, updated = v2_union_reconciler(forge_service)
    original = {
        team: dict(fixture.team_units.get(team, {})) for team in ("1", "2", "3", "4")
    }

    def interrupt(_value):
        raise RuntimeError("fixture interrupted before install")

    with pytest.raises(RuntimeError, match="fixture interrupted"):
        updated.enroll_credential(lambda: None, interrupt)
    assert {team: fixture.team_units.get(team, {}) for team in original} == original
    env: dict[str, str] = {}
    updated.enroll_credential(
        lambda: env.get(KEY), lambda value: env.update({KEY: value})
    )
    assert all(
        fixture.team_units[team].get("repo.actions") == "read" for team in original
    )


def test_v2_existing_account_auth_failure_refuses_before_patch(forge_service):  # noqa: F811
    # Pre-sync validation: with an existing account that no longer
    # authenticates, enroll must refuse before PATCHing any team.
    fixture, updated = v2_union_reconciler(forge_service)
    updated.enroll()
    assert fixture.team_patches
    patches_before = len(fixture.team_patches)
    fixture.fail_account_auth = True
    with pytest.raises(Refusal, match="401"):
        updated.enroll()
    assert len(fixture.team_patches) == patches_before


def test_v2_rollback_recheck_preserves_concurrent_before_patch(forge_service):  # noqa: F811
    # Review 731 finding 1: an excess grant lands between rollback's
    # first GET (still UNITS) and its restore PATCH. The re-check GET
    # must see it, skip the restore, and report unconfirmed instead of
    # overwriting the concurrent value with the snapshot.
    fixture, updated = v2_union_reconciler(forge_service)
    fixture.patch_fail_teams = {"2"}
    excess = {
        "repo.code": "write",
        "repo.pulls": "write",
        "repo.actions": "read",
        "repo.admin": "read",
    }
    rollback_gets = {"count": 0}

    def inject_on_recheck(fixture, team):
        if team != "1" or fixture._patch_attempts.get("2", 0) < 1:
            return
        rollback_gets["count"] += 1
        if rollback_gets["count"] == 2:
            # Second rollback GET (the re-check): land the excess now,
            # before its response is built.
            fixture.team_units["1"] = dict(excess)

    fixture.on_team_get = inject_on_recheck
    with pytest.raises(Refusal, match="rollback could not be confirmed"):
        updated.enroll()
    fixture.on_team_get = None
    fixture.patch_fail_teams = set()
    assert fixture.team_units["1"] == excess
    assert fixture.team_units["2"] == {"repo.code": "read", "repo.pulls": "write"}
    assert not fixture.accounts
    # The concurrent excess is visible to the next preflight, which
    # refuses rather than downgrading it.
    with pytest.raises(Refusal, match="approved repository"):
        updated.enroll()


def test_v2_post_sync_store_failure_unconfirmed_rollback_is_reported(forge_service):  # noqa: F811
    # Review 731 finding 2: the credential store raises RuntimeError and
    # every rollback restore is a no-op. The failure must surface as an
    # unconfirmed-rollback Refusal (with the store error as cause), not
    # re-raise the store error while teams stay patched.
    fixture, updated = v2_union_reconciler(forge_service)

    def interrupt(_value):
        raise RuntimeError("fixture interrupted before install")

    fixture.noop_patch_attempts = {("1", 2), ("2", 2), ("3", 2), ("4", 2)}
    with pytest.raises(Refusal, match="rollback could not be confirmed") as info:
        updated.enroll_credential(lambda: None, interrupt)
    assert isinstance(info.value.__cause__, RuntimeError)
    assert all(
        fixture.team_units[team].get("repo.actions") == "read"
        for team in ("1", "2", "3", "4")
    )


def test_v2_git_config_write_failure_rolls_back(forge_service):  # noqa: F811
    # Review 731 finding 3: the final git-config write fails after the
    # credential was issued and stored. Teams must roll back, and a
    # retry (reusing the stored credential) must converge.
    fixture, updated = v2_union_reconciler(forge_service)
    original = {
        "1": {"repo.code": "write", "repo.pulls": "write"},
        "2": {"repo.code": "read", "repo.pulls": "write"},
        "3": {},
        "4": {},
    }
    fixture.fs_write_failure = True
    with pytest.raises(Refusal, match="503"):
        updated.enroll()
    assert {
        team: dict(fixture.team_units.get(team, {})) for team in original
    } == original
    fixture.fs_write_failure = False
    updated.enroll()
    assert all(
        fixture.team_units[team].get("repo.actions") == "read" for team in original
    )
    assert (
        fixture.files[(updated.e.profile, updated.git_config_path)]
        == updated.git_config
    )


def test_v2_final_sweep_catches_excess_on_already_passed_team(forge_service):  # noqa: F811
    # Review 768: teams 1, 2, and 4 are already at UNITS and are passed
    # before team 3 needs repair. An excess grant landing on team 2
    # during team 3's PATCH was never re-read, so enroll succeeded
    # with the excess in place. The final sweep must refuse and roll
    # team 3 back, preserving the concurrent excess on team 2.
    fixture, updated = v2_union_reconciler(forge_service)
    fixture.team_units["1"] = {
        "repo.code": "write",
        "repo.pulls": "write",
        "repo.actions": "read",
    }
    fixture.team_units["2"] = {
        "repo.code": "read",
        "repo.pulls": "write",
        "repo.actions": "read",
    }
    fixture.team_units["4"] = {
        "repo.code": "read",
        "repo.pulls": "write",
        "repo.actions": "read",
    }

    def add_excess(fixture, team):
        if team == "3":
            fixture.team_units["2"] = {
                "repo.code": "read",
                "repo.pulls": "write",
                "repo.actions": "read",
                "repo.admin": "read",
            }

    fixture.on_patch = add_excess
    with pytest.raises(Refusal, match="approved repository"):
        updated.enroll()
    fixture.on_patch = None
    assert fixture.team_units["2"]["repo.admin"] == "read"
    assert fixture.team_units["3"] == {}  # pre-repair snapshot restored
    assert fixture.team_units["1"]["repo.actions"] == "read"
    assert fixture.team_units["4"]["repo.actions"] == "read"
    assert not fixture.accounts


def test_v2_rollback_restore_patch_carries_team_name(forge_service):  # noqa: F811
    # Review 774: the rollback restore PATCH must also carry the
    # required team name, not just units_map.
    fixture, updated = v2_union_reconciler(forge_service)
    fixture.patch_fail_teams = {"2"}
    with pytest.raises(Refusal):
        updated.enroll()
    assert fixture.team_patch_bodies
    assert all(
        body.get("name") == fixture.team_names.get(team, f"fixture-team-{team}")
        for team, body in fixture.team_patch_bodies
    )
    # Team 1 was applied then restored to its two-unit snapshot.
    restores = [body for team, body in fixture.team_patch_bodies if team == "1"]
    assert restores[-1]["units_map"] == {
        "repo.code": "write",
        "repo.pulls": "write",
    }


def test_v2_truncated_apply_patch_response_rolls_back(forge_service):  # noqa: F811
    # Review 785 finding 1: team 2's PATCH commits, then the response
    # is truncated (IncompleteRead). Api.call must convert it to
    # Refusal so _apply_repairs rolls teams 1 and 2 back, instead of
    # leaking HTTPException and leaving both patched.
    fixture, updated = v2_union_reconciler(forge_service)
    original = {
        team: dict(fixture.team_units.get(team, {})) for team in ("1", "2", "3", "4")
    }
    fixture.corrupt_patch_attempts = {("2", 1)}
    with pytest.raises(Refusal, match="could not be completed"):
        updated.enroll()
    assert {team: fixture.team_units.get(team, {}) for team in original} == original
    assert not fixture.accounts


def test_v2_truncated_rollback_patch_response_is_confirmed_by_read_back(
    forge_service,  # noqa: F811
):
    # Review 785 finding 1 (rollback): team 2 fails, then team 1's
    # rollback restore commits but its response is truncated. The
    # read-back must confirm the snapshot, so the original 503 is
    # reported and no team is left patched.
    fixture, updated = v2_union_reconciler(forge_service)
    original = {
        team: dict(fixture.team_units.get(team, {})) for team in ("1", "2", "3", "4")
    }
    fixture.patch_fail_teams = {"2"}
    fixture.corrupt_patch_attempts = {("1", 2)}  # attempt 1 = apply, 2 = rollback
    with pytest.raises(Refusal, match="503"):
        updated.enroll()
    assert {team: fixture.team_units.get(team, {}) for team in original} == original
    assert not fixture.accounts


def test_api_call_converts_bad_status_line_to_refusal(forge_service):  # noqa: F811
    # Review 785 finding 1: a garbled status line is HTTPException,
    # not OSError/ValueError; it must become Refusal, not leak.
    _, origin = forge_service

    class GarbledOpener:
        def open(self, *args, **kwargs):
            raise http.client.BadStatusLine("garbled status line")

    api = Api(origin, "Authorization", "token synthetic-operator")
    api.opener = GarbledOpener()
    with pytest.raises(Refusal, match="could not be completed"):
        api.call("GET", "/api/v1/teams/1")


def test_v2_final_validation_catches_excess_during_post_sync(forge_service):  # noqa: F811
    # Review 787: all four teams are already at UNITS, so sync_teams
    # PATCHes nothing and its final sweep passes. An excess grant
    # landing during the post-sync git-config write must still be
    # refused (not silently accepted), with the concurrent value
    # preserved and no team PATCH issued.
    fixture, updated = v2_union_reconciler(forge_service)
    fixture.team_units["1"] = {
        "repo.code": "write",
        "repo.pulls": "write",
        "repo.actions": "read",
    }
    fixture.team_units["2"] = {
        "repo.code": "read",
        "repo.pulls": "write",
        "repo.actions": "read",
    }
    fixture.team_units["3"] = {
        "repo.code": "write",
        "repo.pulls": "write",
        "repo.actions": "read",
    }
    fixture.team_units["4"] = {
        "repo.code": "read",
        "repo.pulls": "write",
        "repo.actions": "read",
    }
    excess = {
        "repo.code": "read",
        "repo.pulls": "write",
        "repo.actions": "read",
        "repo.admin": "read",
    }

    def inject_excess():
        fixture.team_units["2"] = dict(excess)

    env: dict[str, str] = {}
    with pytest.raises(Refusal, match="approved repository"):
        updated.enroll_credential(
            lambda: env.get(KEY),
            lambda value: env.update({KEY: value}),
            post_sync=inject_excess,
        )
    assert fixture.team_units["2"] == excess  # concurrent value preserved
    assert fixture.team_patches == []
    # The excess is visible to the next preflight, which refuses
    # rather than downgrading it.
    with pytest.raises(Refusal, match="approved repository"):
        updated.enroll()
