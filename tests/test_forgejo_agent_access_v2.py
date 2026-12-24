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
