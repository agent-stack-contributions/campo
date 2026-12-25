"""Lifecycle hook and policy v2 union migration tests for Forgejo agent access."""

import json
import shutil
import subprocess
import sys
from dataclasses import replace
from uuid import UUID

import pytest

from tests.test_forgejo_agent_access import (
    COMPANY,
    DEVELOPER,
    KEY,
    MODULE,
    POLICY,
    PROJECT,
    RECIPE,
    Reconciler,
    Refusal,
    reconciler,
)
from tests.test_forgejo_agent_access import (
    service as forge_service,  # noqa: F401 -- pytest fixture
)


def test_lifecycle_retry_drift_outage_and_version_fencing(forge_service, tmp_path):  # noqa: F811
    fixture, origin = forge_service
    dev = reconciler(forge_service)
    policy = lifecycle_policy(tmp_path, origin)
    assert invoke_hook(policy, lifecycle_request("terminating", 2)) == "complete"
    prepare = lifecycle_request("preparing", 1)
    prepare["binding"]["dashboard"] = "http://127.0.0.1:1"
    assert invoke_hook(policy, prepare) == "pending"
    assert not fixture.accounts

    prepare["binding"]["dashboard"] = origin
    fixture.dashboard_failure = "write"
    assert invoke_hook(policy, prepare) == "pending"
    assert KEY not in fixture.profiles[dev.e.profile][1]
    fixture.dashboard_failure = None
    assert invoke_hook(policy, prepare) == "complete"
    assert invoke_hook(policy, prepare) == "complete"
    token = fixture.profiles[dev.e.profile][1][KEY]
    assert dev.usable(token)
    assert fixture.last_token_id == 2

    # Retirement retains the original grant after the site policies change.
    update_policy(policy, companies={}, hermesPolicyFile="/unavailable")
    fixture.dashboard_failure = "unavailable"
    terminate = lifecycle_request("terminating", 2)
    assert invoke_hook(policy, terminate) == "pending"
    assert not fixture.members
    assert not fixture.tokens
    assert not dev.usable(token)
    assert KEY in fixture.profiles[dev.e.profile][1]
    assert invoke_hook(policy, prepare) == "pending"
    assert (
        invoke_hook(policy, lifecycle_request("terminating", 2, operation=8))
        == "pending"
    )

    fixture.dashboard_failure = None
    assert invoke_hook(policy, terminate) == "complete"
    assert invoke_hook(policy, terminate) == "complete"
    assert invoke_hook(policy, lifecycle_request("preparing", 3)) == "pending"
    assert dev.e.login in fixture.accounts
    assert KEY not in fixture.profiles[dev.e.profile][1]


def lifecycle_policy(tmp_path, origin):
    operator, dashboard, seed = (
        tmp_path / name for name in ("operator", "dashboard", "seed")
    )
    for path, value in (
        (operator, "synthetic-operator"),
        (dashboard, "synthetic-hermes"),
        (seed, "synthetic test seed, never a real credential"),
    ):
        path.touch(mode=0o600)
        path.write_text(value)
    state = tmp_path / "state"
    state.mkdir(mode=0o700)
    hermes_policy = tmp_path / "hermes-policy.json"
    hermes_policy.write_text(
        json.dumps(
            {
                "companyId": COMPANY,
                "projectId": PROJECT,
                "gatewayHost": "http://127.0.0.1",
                "slots": [
                    {
                        "port": 18642,
                        "adminUrl": origin,
                        "adminTokenFile": str(dashboard),
                    }
                ],
            }
        )
    )
    path = tmp_path / "policy.json"
    path.write_text(
        json.dumps(
            {
                **POLICY,
                "forgejoOrigin": origin,
                "operatorTokenFile": str(operator),
                "setupSeedFile": str(seed),
                "stateDirectory": str(state),
                "hermesPolicyFile": str(hermes_policy),
                "companies": {
                    COMPANY: {
                        PROJECT: {
                            **POLICY["companies"][COMPANY][PROJECT],
                            "roles": {"engineer": "developer", "qa": "reviewer"},
                        }
                    }
                },
            }
        )
    )
    return path


def update_policy(policy, **patch):
    policy.write_text(json.dumps({**json.loads(policy.read_text()), **patch}))


def lifecycle_request(phase, version, operation=7):
    return {
        "companyId": COMPANY,
        "agentId": DEVELOPER,
        "operationId": str(UUID(int=operation)),
        "version": version,
        "phase": phase,
        "binding": {
            "role": "engineer",
            "profile": f"paperclip-{DEVELOPER}",
            "gateway": f"http://127.0.0.1:18642/p/paperclip-{DEVELOPER}",
            "dashboard": None,
        },
    }


def invoke_hook(policy, request):
    node = shutil.which("node")
    assert node is not None
    hook = RECIPE.with_name("lifecycle.mjs").as_uri()
    script = """
        const { createOnAgentLifecycle } = await import(process.argv[1]);
        const callback = createOnAgentLifecycle({python: process.argv[2], policy: process.argv[3]});
        console.log(JSON.stringify(await callback(JSON.parse(process.argv[4]))));
    """
    result = subprocess.run(  # noqa: S603 -- local lifecycle contract, no shell or real credentials
        [
            node,
            "--input-type=module",
            "-e",
            script,
            hook,
            sys.executable,
            str(policy),
            json.dumps(request),
        ],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    response = json.loads(result.stdout)
    assert response["operationId"] == request["operationId"]
    assert response["version"] == request["version"]
    return response["status"]


def test_union_migration_preserves_old_token_if_install_fails(forge_service):  # noqa: F811
    fixture, _ = forge_service
    current = reconciler(forge_service)
    current.enroll()
    env = fixture.profiles[current.e.profile][1]
    old = env[KEY]
    fixture.teams.update(
        {"3": ("fixture-org/second", "write"), "4": ("fixture-org/second", "read")}
    )
    union = replace(
        current.e,
        version=2,
        grants={current.e.repository: "developer", "fixture-org/second": "reviewer"},
        teams={
            current.e.repository: {"developer": 1, "reviewer": 2},
            "fixture-org/second": {"developer": 3, "reviewer": 4},
        },
        negative=("fixture-org/probe",),
    )
    updated = Reconciler(
        current.forge,
        current.hermes,
        union,
        b"synthetic test seed, never a real credential",
    )
    fixture.dashboard_failure = "write"
    with pytest.raises(RuntimeError):
        updated.enroll()
    assert env[KEY] == old
    assert current.usable(old)
    fixture.dashboard_failure = None
    updated.enroll()
    assert updated.usable(env[KEY])
    assert env[KEY] != old
    assert not current.usable(old)
    assert fixture.members == {("1", union.login), ("4", union.login)}
    assert len(fixture.tokens) == 1
    updated.enroll()
    assert len(fixture.tokens) == 1


def v2_union_reconciler(service, *, negative=("fixture-org/probe",)):
    fixture, _ = service
    current = reconciler(service)
    fixture.teams.update(
        {"3": ("fixture-org/second", "write"), "4": ("fixture-org/second", "read")}
    )
    union = replace(
        current.e,
        version=2,
        grants={current.e.repository: "developer", "fixture-org/second": "reviewer"},
        teams={
            current.e.repository: {"developer": 1, "reviewer": 2},
            "fixture-org/second": {"developer": 3, "reviewer": 4},
        },
        negative=negative,
    )
    return fixture, Reconciler(
        current.forge,
        current.hermes,
        union,
        b"synthetic test seed, never a real credential",
    )


def test_v2_refused_apply_patches_no_team_when_later_team_exceeds_units(forge_service):  # noqa: F811
    fixture, updated = v2_union_reconciler(forge_service)
    # Team 1 is missing repo.actions (repairable), but reviewer team 2
    # grants repo.actions:write, more than UNITS allows. Preflighting
    # every team must refuse before team 1 is PATCHed.
    fixture.team_units["2"] = {
        "repo.code": "read",
        "repo.pulls": "write",
        "repo.actions": "write",
    }
    with pytest.raises(Refusal, match="approved repository"):
        updated.enroll()
    assert fixture.team_patches == []
    assert fixture.team_units["1"] == {"repo.code": "write", "repo.pulls": "write"}
    assert fixture.team_units["2"]["repo.actions"] == "write"
    assert not fixture.accounts
    assert not fixture.members
    assert not fixture.tokens


def test_v2_refused_apply_patches_no_team_when_negative_probe_invalid(forge_service):  # noqa: F811
    # Every team is missing repo.actions (repairable), but the negative
    # probe names no existing private repository. The probe must be
    # preflighted before any team is PATCHed.
    fixture, updated = v2_union_reconciler(
        forge_service, negative=("fixture-org/unapproved",)
    )
    with pytest.raises(Refusal):
        updated.enroll()
    assert fixture.team_patches == []
    assert fixture.team_units["1"] == {"repo.code": "write", "repo.pulls": "write"}
    assert not fixture.accounts
    assert not fixture.members
    assert not fixture.tokens


def test_v2_empty_grants_via_enroll_credential_patches_no_team(forge_service):  # noqa: F811
    # Direct enroll_credential() is the lead path; empty grants must retire
    # before sync_teams() PATCHes any team missing repo.actions.
    fixture, _ = forge_service
    current = reconciler(forge_service)
    fixture.teams.update(
        {"3": ("fixture-org/second", "write"), "4": ("fixture-org/second", "read")}
    )
    union = replace(
        current.e,
        version=2,
        grants={},
        teams={
            current.e.repository: {"developer": 1, "reviewer": 2},
            "fixture-org/second": {"developer": 3, "reviewer": 4},
        },
        negative=("fixture-org/probe",),
    )
    updated = Reconciler(
        current.forge,
        current.hermes,
        union,
        b"synthetic test seed, never a real credential",
    )
    updated.enroll_credential(lambda: None, lambda value: None)
    assert fixture.team_patches == []
    assert fixture.team_units["1"] == {"repo.code": "write", "repo.pulls": "write"}
    assert fixture.team_units.get("4", {}).get("repo.actions") is None
    assert not fixture.tokens


def test_v2_repair_only_refuses_before_patch_without_account(forge_service):  # noqa: F811
    fixture, updated = v2_union_reconciler(forge_service)
    with pytest.raises(Refusal):
        MODULE["tokens"].enroll(
            updated, lambda: None, lambda value: None, repair_only=True
        )
    assert fixture.team_patches == []
    assert fixture.team_units["1"] == {"repo.code": "write", "repo.pulls": "write"}


def test_v2_malformed_units_refuse_without_patch(forge_service):  # noqa: F811
    for malformed in (
        {"repo.code": [], "repo.pulls": "write"},
        {"repo.code": {"level": "write"}, "repo.pulls": "write"},
        ["repo.code", "repo.pulls"],
    ):
        fixture, updated = v2_union_reconciler(forge_service)
        fixture.team_units["1"] = malformed
        with pytest.raises(Refusal):
            updated.enroll()
        assert fixture.team_patches == []
        assert not fixture.accounts


def test_v2_patch_failure_rolls_back_and_retry_converges(forge_service):  # noqa: F811
    fixture, updated = v2_union_reconciler(forge_service)
    original = {team: dict(units) for team, units in fixture.team_units.items()}
    fixture.patch_fail_teams = {"2"}
    with pytest.raises(Refusal, match="503"):
        updated.enroll()
    # Team 1 was patched before team 2 failed; it must be restored.
    assert fixture.team_units == original
    assert not fixture.accounts
    fixture.patch_fail_teams = set()
    updated.enroll()
    assert fixture.team_units["1"]["repo.actions"] == "read"
    assert fixture.team_units["2"]["repo.actions"] == "read"
    assert fixture.team_units["3"]["repo.actions"] == "read"
    assert fixture.team_units["4"]["repo.actions"] == "read"


def test_v2_concurrent_excess_grant_is_refused_not_downgraded(forge_service):  # noqa: F811
    fixture, updated = v2_union_reconciler(forge_service)

    def add_excess(fixture, team):
        if team == "1":
            # Concurrent change lands after preflight, before team 2 is PATCHed.
            fixture.team_units["2"] = {
                "repo.code": "read",
                "repo.pulls": "write",
                "repo.admin": "read",
            }

    fixture.on_patch = add_excess
    with pytest.raises(Refusal, match="approved repository"):
        updated.enroll()
    fixture.on_patch = None
    # Team 1 rolled back; the concurrent excess on team 2 was preserved.
    assert fixture.team_units["1"] == {"repo.code": "write", "repo.pulls": "write"}
    assert fixture.team_units["2"]["repo.admin"] == "read"
    assert not fixture.accounts


def test_v2_verification_get_failure_rolls_back_current_team(forge_service):  # noqa: F811
    # Review 729 finding 1: PATCH succeeds, verification GET 503s. The
    # current team must be rolled back, not left at the applied UNITS.
    fixture, updated = v2_union_reconciler(forge_service)
    original = {team: dict(units) for team, units in fixture.team_units.items()}
    fixture.get_fail_once_after_patch = {"1"}
    with pytest.raises(Refusal, match="503"):
        updated.enroll()
    assert fixture.team_units == original
    assert not fixture.accounts
    fixture.get_fail_once_after_patch = set()
    updated.enroll()
    assert fixture.team_units["1"]["repo.actions"] == "read"


def test_v2_verification_mismatch_preserves_concurrent_and_refuses(forge_service):  # noqa: F811
    # A concurrent excess lands after our PATCH, before the read-back.
    # Verification must refuse, and rollback must preserve the concurrent
    # value rather than overwrite it with the snapshot.
    fixture, updated = v2_union_reconciler(forge_service)

    def add_excess_after_patch(fixture, team):
        if team == "1":
            fixture.team_units["1"] = {
                "repo.code": "write",
                "repo.pulls": "write",
                "repo.actions": "read",
                "repo.admin": "read",
            }

    fixture.after_patch = add_excess_after_patch
    with pytest.raises(Refusal, match="rollback could not be confirmed"):
        updated.enroll()
    fixture.after_patch = None
    assert fixture.team_units["1"]["repo.admin"] == "read"
    assert fixture.team_units["2"] == {"repo.code": "read", "repo.pulls": "write"}
    assert not fixture.accounts


def test_v2_excess_on_already_compliant_team_is_refused(forge_service):  # noqa: F811
    # Review 729 finding 2, second case: team 2 is already exact at
    # preflight, so preflight plans no repair for it. An excess grant
    # landing while team 1 is repaired must be caught when team 2 is
    # re-read in the apply phase.
    fixture, updated = v2_union_reconciler(forge_service)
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

    def add_excess(fixture, team):
        if team == "1":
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
    # Team 1 rolled back; the concurrent excess on team 2 was preserved.
    assert fixture.team_units["1"] == {"repo.code": "write", "repo.pulls": "write"}
    assert fixture.team_units["2"]["repo.admin"] == "read"
    assert not fixture.accounts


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
