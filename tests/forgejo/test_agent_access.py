"""Opt-in live checks against the pinned disposable Forgejo fixture."""

import base64
import json
import os
import subprocess
from dataclasses import replace
from importlib import import_module
from urllib.parse import urlsplit

import pytest

from control_plane.sandbox import access_check, lead_access, repository_access
from tests.test_forgejo_agent_access import (
    COMPANY,
    DEVELOPER,
    KEY,
    PROJECT,
    REVIEWER,
    Api,
    Enrollment,
    Reconciler,
    service,  # noqa: F401 -- pytest fixture registration
)

agent_tokens = import_module("components.git-host.forgejo.agent-access.tokens")


def git(agent, token, *args, cwd=None, denied=False):
    auth = base64.b64encode(f"{agent}:{token}".encode()).decode()
    env = {
        **os.environ,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_COUNT": "2",
        "GIT_CONFIG_KEY_0": "http.extraHeader",
        "GIT_CONFIG_VALUE_0": "Authorization: Basic " + auth,
        "GIT_CONFIG_KEY_1": "credential.helper",
        "GIT_CONFIG_VALUE_1": "",
        "GIT_TERMINAL_PROMPT": "0",
    }
    result = subprocess.run(  # noqa: S603 -- disposable fixture and fixed Git arguments
        ["git", *args],  # noqa: S607 -- qualification Git from PATH
        env=env,
        cwd=cwd,
        capture_output=True,
        timeout=30,
        check=False,
    )
    assert (result.returncode != 0) is denied, "Unexpected disposable Git result"


@pytest.mark.parametrize("forge", [{"actions": True}], indirect=True)
def test_agent_credential_with_git_and_pr_api(forge, service, tmp_path):  # noqa: F811 -- pytest fixture
    hermes_fixture, hermes_origin = service
    repo = "/repos/sample-studio/example-project"
    assert forge.api("owner", "PATCH", repo, {"has_actions": True})[0] == 200
    status, _ = forge.api(
        "owner",
        "POST",
        repo + "/branch_protections",
        {
            "rule_name": "main",
            "enable_push": False,
            "enable_force_push": False,
        },
    )
    assert status == 201
    teams: dict[str, dict[str, int]] = {}
    for role, code in (("developer", "write"), ("reviewer", "read")):
        status, team = forge.api(
            "owner",
            "POST",
            "/orgs/sample-studio/teams",
            {
                "name": "campo-" + role,
                "permission": code,
                "units": ["repo.code", "repo.pulls"],
                "units_map": {"repo.code": code, "repo.pulls": "write"},
                "includes_all_repositories": False,
                "can_create_org_repo": False,
            },
        )
        assert status == 201
        teams[role] = team["id"]
        assert forge.api("owner", "PUT", f"/teams/{team['id']}" + repo)[0] == 204
    policy = {
        "companies": {
            COMPANY: {
                PROJECT: {
                    "owner": "sample-studio",
                    "repo": "example-project",
                    "teams": teams,
                }
            }
        }
    }
    reconciler = {}
    for role, agent in (("developer", DEVELOPER), ("reviewer", REVIEWER)):
        enrollment = Enrollment.approved(policy, COMPANY, PROJECT, agent, role)
        hermes_fixture.profiles[enrollment.profile] = (enrollment.marker, {})
        reconciler[role] = Reconciler(
            Api(forge.origin, "Authorization", "token " + forge.tokens["owner"]),
            Api(hermes_origin, "X-Hermes-Session-Token", "synthetic-hermes"),
            enrollment,
            b"disposable native contract test seed",
        )
        reconciler[role].enroll()
    # Teams were created without repo.actions; enroll must have repaired
    # both to exactly UNITS, and the issued token must effectively be
    # able to read Actions on the approved repository.
    for role, code in (("developer", "write"), ("reviewer", "read")):
        _, team = reconciler[role].forge.call(
            "GET", f"/api/v1/teams/{teams[role]}", ok=(200,)
        )
        assert team["units_map"] == {
            "repo.code": code,
            "repo.pulls": "write",
            "repo.actions": "read",
        }
    dev, rev = reconciler["developer"], reconciler["reviewer"]
    dev_token = hermes_fixture.profiles[dev.e.profile][1][KEY]
    rev_token = hermes_fixture.profiles[rev.e.profile][1][KEY]
    assert dev_token != rev_token
    # The Actions read must be caused by repo.actions, not by team
    # membership alone: with the grant removed from the team, both
    # issued tokens are refused on the real Actions runs endpoint;
    # restoring the grant (name + units_map, as sync_teams sends)
    # makes both succeed.
    for role, code in (("developer", "write"), ("reviewer", "read")):
        token = hermes_fixture.profiles[reconciler[role].e.profile][1][KEY]
        without = {
            "repo.code": code,
            "repo.pulls": "write",
        }
        assert (
            forge.api(
                "owner",
                "PATCH",
                f"/teams/{teams[role]}",
                {"name": "campo-" + role, "units_map": without},
            )[0]
            == 200
        )
        assert (
            reconciler[role].forge.call(
                "GET",
                "/api/v1" + repo + "/actions/runs",
                ok=(403,),
                authorization="token " + token,
            )[0]
            == 403
        )
        assert (
            forge.api(
                "owner",
                "PATCH",
                f"/teams/{teams[role]}",
                {
                    "name": "campo-" + role,
                    "units_map": {
                        **without,
                        "repo.actions": "read",
                    },
                },
            )[0]
            == 200
        )
        assert (
            reconciler[role].forge.call(
                "GET",
                "/api/v1" + repo + "/actions/runs",
                ok=(200,),
                authorization="token " + token,
            )[0]
            == 200
        )
    dev.enroll()
    assert hermes_fixture.profiles[dev.e.profile][1][KEY] == dev_token
    dev_dir, rev_dir = tmp_path / "developer", tmp_path / "reviewer"
    url = forge.origin + "/sample-studio/example-project.git"
    git(dev.e.login, dev_token, "clone", url, str(dev_dir))
    git(dev.e.login, dev_token, "switch", "-c", "agent-feature", cwd=dev_dir)
    git(
        dev.e.login,
        dev_token,
        "-c",
        "user.name=Fixture",
        "-c",
        "user.email=fixture@example.org",
        "commit",
        "--allow-empty",
        "-m",
        "Synthetic agent feature",
        cwd=dev_dir,
    )
    git(
        dev.e.login,
        dev_token,
        "push",
        "origin",
        "HEAD:refs/heads/agent-feature",
        cwd=dev_dir,
    )
    git(
        dev.e.login,
        dev_token,
        "push",
        "origin",
        "HEAD:refs/heads/main",
        cwd=dev_dir,
        denied=True,
    )
    _, pull = dev.forge.call(
        "POST",
        "/api/v1" + repo + "/pulls",
        {
            "title": "Synthetic feature",
            "base": "main",
            "head": "agent-feature",
        },
        ok=(201,),
        authorization="token " + dev_token,
    )
    git(rev.e.login, rev_token, "clone", url, str(rev_dir))
    git(
        rev.e.login,
        rev_token,
        "push",
        "origin",
        "HEAD:refs/heads/reviewer-write",
        cwd=rev_dir,
        denied=True,
    )
    rev.forge.call(
        "POST",
        f"/api/v1{repo}/pulls/{pull['number']}/reviews",
        {
            "body": "Synthetic review",
            "event": "APPROVED",
        },
        ok=(200, 201),
        authorization="token " + rev_token,
    )
    git(
        dev.e.login,
        dev_token,
        "ls-remote",
        forge.origin + "/sample-studio/unrelated-project.git",
        denied=True,
    )
    status, _ = dev.forge.call(
        "GET",
        "/api/v1/repos/sample-studio/unrelated-project/contents",
        ok=(403, 404),
        authorization="token " + dev_token,
    )
    assert status in (403, 404)
    dev.retire()
    assert KEY not in hermes_fixture.profiles[dev.e.profile][1]
    status, _ = dev.forge.call(
        "GET", "/api/v1" + repo, ok=(401,), authorization="token " + dev_token
    )
    assert status == 401
    git(dev.e.login, dev_token, "ls-remote", url, denied=True)
    assert rev.usable(rev_token)


def test_union_credential_migrates_without_revoking_before_install(
    forge, tmp_path, monkeypatch
):
    owner = "sample-studio"
    a, b = f"{owner}/example-project", f"{owner}/second-project"
    assert (
        forge.api(
            "owner",
            "POST",
            f"/orgs/{owner}/repos",
            {
                "name": "second-project",
                "private": True,
                "auto_init": True,
            },
        )[0]
        == 201
    )
    teams: dict[str, dict[str, int]] = {}
    for target in (a, b):
        teams[target] = {}
        for role, code in (("developer", "write"), ("reviewer", "read")):
            status, team = forge.api(
                "owner",
                "POST",
                f"/orgs/{owner}/teams",
                {
                    "name": target.split("/")[1] + "-" + role,
                    "permission": code,
                    "units": ["repo.code", "repo.pulls"],
                    "units_map": {"repo.code": code, "repo.pulls": "write"},
                    "includes_all_repositories": False,
                    "can_create_org_repo": False,
                },
            )
            assert status == 201
            teams[target][role] = team["id"]
            assert (
                forge.api("owner", "PUT", f"/teams/{team['id']}/repos/{target}")[0]
                == 204
            )
    api = Api(forge.origin, "Authorization", "token " + forge.tokens["owner"])
    seed = b"disposable native union test seed"
    v1 = Enrollment(
        COMPANY,
        PROJECT,
        DEVELOPER,
        "developer",
        owner,
        "example-project",
        teams[a]["developer"],
    )
    old = Reconciler(api, None, v1, seed)
    v2 = replace(
        v1,
        version=2,
        grants={a: "developer", b: "reviewer"},
        teams=teams,
        negative=(f"{owner}/unrelated-project",),
    )
    new = Reconciler(api, None, v2, seed)
    env: dict[str, str] = {}

    def load():
        return env.get(KEY)

    def store(value):
        env[KEY] = value

    def interrupt(_value):
        raise RuntimeError("fixture interrupted before install")

    old.enroll_credential(load, store)
    previous = load()
    with pytest.raises(RuntimeError, match="fixture interrupted"):
        new.enroll_credential(load, interrupt)
    assert load() == previous
    assert old.usable(previous)
    new.enroll_credential(load, store)
    assert new.usable(load())
    assert not old.usable(previous)
    assert len(new.managed_tokens()) == 1
    for _target, roles in teams.items():
        for role, team_id in roles.items():
            code = "write" if role == "developer" else "read"
            _, team = api.call("GET", f"/api/v1/teams/{team_id}", ok=(200,))
            assert team["units_map"] == {
                "repo.code": code,
                "repo.pulls": "write",
                "repo.actions": "read",
            }
    # An authenticated account with only an unrelated repository must see neither target.
    unauthorized = replace(v2, agent=REVIEWER, grants={}, negative=(a, b, *v2.negative))
    denied = Reconciler(api, None, unauthorized, seed)
    denied.enroll_credential(lambda: None, interrupt)
    assert not denied.account(create=False)
    for target in (a, b):
        assert forge.api("outsider", "GET", "/repos/" + target)[0] == 404

    verify_revoked_lead_repair(tmp_path, monkeypatch, new, load, store)


def verify_revoked_lead_repair(tmp_path, monkeypatch, new, load, store):
    # Revoke the stored lead credential on the real Forgejo, then run one tick.
    mounted = tmp_path / "team"
    mounted.mkdir()
    (mounted / repository_access.FILE).write_text(
        json.dumps(
            {
                "version": 2,
                "primaryRepository": new.e.repo,
            }
        )
    )
    monkeypatch.setattr(lead_access, "grant", lambda *_a, **_kw: new.e)
    monkeypatch.setattr(lead_access, "reconciler_for", lambda *_a: new)
    monkeypatch.setattr(lead_access, "profile_token", load)
    monkeypatch.setattr(lead_access, "profile_env", store)
    revoked = load()
    assert access_check.probe(new, revoked) == "ok"
    access_check.tokens.revoke(new, new.managed_tokens())
    assert access_check.probe(new, revoked) == "stale"
    access_check.tick(tmp_path, urlsplit(new.forge.origin).port, 10000)
    assert load() != revoked
    assert new.usable(load())
    assert access_check.read_status(tmp_path)["state"] == "ok"


def test_new_team_two_units_then_patch_adds_repo_actions_keeps_permission(forge):
    """Creation with the two pre-repo.actions units keeps the repo.code
    permission, and a name + units_map PATCH (as sync_teams sends, since
    EditTeamOption requires name) adds repo.actions without changing
    that permission. Unproven until run
    against real Forgejo; this test is the evidence for review 772."""
    for role, code in (("developer", "write"), ("reviewer", "read")):
        create = {
            key: level
            for key, level in agent_tokens.UNITS[role].items()
            if key != "repo.actions"
        }
        status, team = forge.api(
            "owner",
            "POST",
            "/orgs/sample-studio/teams",
            {
                "name": "actions-" + role,
                "permission": code,
                "units": list(create),
                "units_map": create,
                "includes_all_repositories": False,
                "can_create_org_repo": False,
            },
        )
        assert status == 201, team
        assert team["permission"] == code, team
        assert team["units_map"] == create, team
        assert (
            forge.api(
                "owner",
                "PUT",
                f"/teams/{team['id']}/repos/sample-studio/example-project",
            )[0]
            == 204
        )
        status, patched = forge.api(
            "owner",
            "PATCH",
            f"/teams/{team['id']}",
            {"name": team["name"], "units_map": dict(agent_tokens.UNITS[role])},
        )
        assert status == 200, patched
        assert patched["units_map"] == agent_tokens.UNITS[role], patched
        assert patched["permission"] == code, patched
