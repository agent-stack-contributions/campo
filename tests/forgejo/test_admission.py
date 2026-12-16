"""An unsafe old policy and interrupted reconciliation must remain quarantined."""

import json

import pytest

from .native import ROOT, command

ROUTE = "/repos/sample-studio/example-project"


def test_existing_drift_and_failed_audit_leave_policy_closed(forge):
    forge.policy()
    assert (
        forge.api(
            "owner", "PATCH", ROUTE + "/branch_protections/main", {"enable_push": True}
        )[0]
        == 200
    )
    _, teams = forge.api("owner", "GET", "/orgs/sample-studio/teams")
    authors = next(t for t in teams if t["name"] == "example-project-authors")
    assert (
        forge.api("owner", "PUT", f"/teams/{authors['id']}/members/fixture-outsider")[0]
        == 204
    )
    with pytest.raises(
        AssertionError, match="Refuse unexpected members or repository grants"
    ):
        forge.policy()
    _, held = forge.api("owner", "GET", ROUTE + "/branch_protections/main")
    assert not held["enable_push"]
    assert held["merge_whitelist_usernames"] == []
    assert held["status_check_contexts"] == ["policy/admission-pending"]
    forge.events.append(
        {"case": "unsafe-existing-policy-quarantined-on-failure", "protection": held}
    )
    assert (
        forge.api(
            "owner", "DELETE", f"/teams/{authors['id']}/members/fixture-outsider"
        )[0]
        == 204
    )
    forge.policy()
    assert "changed=0 " in forge.policy()


@pytest.mark.parametrize("forge", [{"page_cap": 20}], indirect=True)
def test_grant_on_late_repository_team_is_not_missed(forge):
    forge.policy()
    for number in range(22):
        status, team = forge.api(
            "owner",
            "POST",
            "/orgs/sample-studio/teams",
            {
                "name": f"late-grant-{number}",
                "permission": "read",
                "units_map": {"repo.code": "read", "repo.pulls": "read"},
                "units": ["repo.code", "repo.pulls"],
                "includes_all_repositories": False,
                "can_create_org_repo": False,
            },
        )
        assert status == 201
        assert (
            forge.api(
                "owner",
                "PUT",
                f"/teams/{team['id']}/repos/sample-studio/example-project",
            )[0]
            == 204
        )
    assert (
        forge.api("owner", "PUT", f"/teams/{team['id']}/members/fixture-verifier")[0]
        == 204
    )
    _, teams = forge.api("owner", "GET", ROUTE + "/teams")
    assert len(teams) == 26, (
        "This pinned endpoint must return all teams without pagination"
    )
    with pytest.raises(
        AssertionError, match="Refuse overlapping team grants to delivery identities"
    ) as refusal:
        forge.policy()
    forge.events.append(
        {
            "case": "late-team-overlap-denied",
            "team_count": len(teams),
            "operator_refusal": str(refusal.value)[-1800:],
        }
    )


def test_native_snapshot_preserves_policy_and_records_effective_grants(forge):
    policy_output = forge.policy(verbose=True)
    assert forge.tokens["owner"] not in policy_output
    _, before = forge.api("owner", "GET", ROUTE + "/branch_protections/main")
    destination = forge.root / "snapshot"
    output = command(
        [
            "ansible-playbook",
            "-i",
            str(forge.root / "hosts.yml"),
            "components/git-host/forgejo/deploy/forgejo-snapshot.yml",
            "-vvv",
            "-e",
            "stack_forgejo_snapshot_directory=" + str(destination),
        ],
        cwd=ROOT,
    )
    assert "failed=0" in output
    assert forge.tokens["owner"] not in output
    captured = json.loads(
        (destination / "sample-studio--example-project.json").read_text()
    )
    assert captured["protections"][0] == before
    permissions = {
        row["user"]["login"]: row["permission"]
        for row in captured["effective_permissions"]
    }
    assert set(permissions) == {
        "fixture-owner",
        "fixture-author",
        "fixture-reviewer",
        "fixture-verifier",
        "fixture-merger",
    }
    assert permissions["fixture-author"] == "read"
    assert permissions["fixture-reviewer"] == "read"
    assert permissions["fixture-verifier"] == "read"
    assert permissions["fixture-merger"] == "write"
    assert captured["branch"]["name"] == "main"
    assert forge.tokens["owner"] not in json.dumps(captured)
    teams = list(destination.glob("*--team-*.json"))
    assert len(teams) == 4
    assert all(json.loads(path.read_text())["members"] for path in teams)
    assert forge.api("owner", "GET", ROUTE + "/branch_protections/main")[1] == before
    assert all(path.stat().st_mode & 0o777 == 0o600 for path in destination.iterdir())
    forge.events.append(
        {
            "case": "native-read-only-snapshot",
            "granting_teams": len(teams),
            "policy_unchanged": True,
            "verbose_operator_token_exposed": False,
        }
    )
