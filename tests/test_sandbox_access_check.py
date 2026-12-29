"""Exercise the access timer without reading any real credentials."""

import getpass
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import Mock

import pytest

from control_plane.git_access import agent_access
from control_plane.sandbox import access_check as health
from control_plane.sandbox import (
    forge_access_config,
    install,
    lead_access,
    repository_access,
    team,
)

REPO = "campo-team/demo"
PROBE = "campo-team/campo-access-probe"
REVOKED = "a" * 40
REPLACEMENT = "b" * 40
NOW = 10_000


@pytest.fixture
def sandbox(tmp_path, monkeypatch):
    directory = tmp_path / "team"
    directory.mkdir()
    (directory / repository_access.FILE).write_text(
        json.dumps({"version": 2, "primaryRepository": "demo"})
    )
    e = SimpleNamespace(
        agent="agent",
        company="company",
        project="project",
        login="pc-lead",
        grants={REPO: "developer"},
        negative=(PROBE,),
        token_name="campo-test",  # noqa: S106 -- label, not a credential
        version=2,
        teams={REPO: {"developer": 1}},
    )
    reconciler = Mock(e=e, tokens="/tokens", basic="Basic fixture")
    rows: list[dict[str, Any]] = []
    env = [REVOKED]
    reconciler.managed_tokens.side_effect = lambda: rows.copy()
    reconciler.forge.pages.side_effect = lambda path, **_: iter(
        rows.copy() if path == "/tokens" else [{"full_name": REPO, "private": True}]
    )
    monkeypatch.setattr(lead_access, "grant", Mock(return_value=e))
    monkeypatch.setattr(lead_access, "reconciler_for", Mock(return_value=reconciler))
    monkeypatch.setattr(lead_access, "profile_token", lambda: env[0])
    monkeypatch.setattr(
        lead_access, "profile_env", lambda value: env.__setitem__(0, value)
    )
    monkeypatch.setattr(health, "alert_owner", Mock())

    def send(method, path, body=None, *, authorization=None, **_):
        if method == "POST":
            assert path == "/tokens"
            assert body["repositories"] == [{"owner": "campo-team", "name": "demo"}]
            rows.append(
                {
                    "id": 9,
                    "name": body["name"],
                    "token_last_eight": REPLACEMENT[-8:],
                    "scopes": body["scopes"],
                }
            )
            return 201, {"id": 9, "sha1": REPLACEMENT}
        if path == "/api/v1/teams/1":
            return 200, {
                "permission": "write",
                "units_map": agent_access.tokens.UNITS["developer"],
                "includes_all_repositories": False,
                "can_create_org_repo": False,
            }
        if path.startswith("/api/v1/teams/"):
            return 200, {}
        if not authorization:
            assert path == "/api/v1/repos/" + PROBE
            return 200, {"full_name": PROBE, "private": True}
        if authorization == "token " + REVOKED:
            return 401, None
        if path.endswith("/user"):
            return 403, None  # The repository-scoped token lacks read:user.
        if path.endswith(PROBE):
            return 404, None
        return 200, {
            "full_name": REPO,
            "permissions": {"pull": True, "push": True, "admin": False},
        }

    reconciler.forge.call.side_effect = send
    return tmp_path, reconciler, env, send


@pytest.mark.parametrize("initial_token", [REVOKED, None], ids=["revoked", "missing"])
def test_token_repaired_in_one_tick_with_no_membership_writes(sandbox, initial_token):
    private, reconciler, env, _ = sandbox
    env[0] = initial_token
    health.tick(private, 3300, NOW)
    row = health.read_status(private)
    assert row["state"] == "ok"
    assert row["token_last_eight"] == REPLACEMENT[-8:]
    assert row["token_created_at"] == NOW
    assert env == [REPLACEMENT]
    assert (private / health.STATUS).stat().st_mode & 0o777 == 0o600
    assert REPLACEMENT not in (private / health.STATUS).read_text()
    reconciler.account.assert_called_once_with(create=False)
    assert [
        a.args[:2] for a in reconciler.forge.call.call_args_list if a.args[0] != "GET"
    ] == [("POST", "/tokens")]
    assert health.doctor_result(private, "agent", NOW).ok
    assert not health.doctor_result(private, "agent", NOW + 1800).ok


@pytest.mark.parametrize("code", [403, 404])
def test_repository_denial_never_repairs(sandbox, code):
    private, reconciler, _, _ = sandbox
    reconciler.forge.call.side_effect = [(401, None), (code, None)]
    health.tick(private, 3300, NOW)
    assert health.read_status(private)["state"] == "wrong-grant"
    assert health.doctor_result(private, "agent", NOW).detail == "wrong grant"
    assert all(a.args[0] == "GET" for a in reconciler.forge.call.call_args_list)
    reconciler.account.assert_not_called()


def test_membership_drift_cannot_be_repaired(sandbox):
    private, reconciler, _, send = sandbox
    reconciler.forge.call.side_effect = lambda *a, **kw: (
        (404, None) if "/members/" in a[1] else send(*a, **kw)
    )
    health.tick(private, 3300, NOW)
    assert health.read_status(private)["state"] == "repair-failed"
    assert all(a.args[0] == "GET" for a in reconciler.forge.call.call_args_list)


@pytest.mark.parametrize("initial_token", [REVOKED, None], ids=["revoked", "missing"])
def test_hourly_limit_and_one_alert_after_three_consecutive_failures(
    sandbox, initial_token
):
    private, reconciler, env, send = sandbox
    env[0] = initial_token

    def fail(*args, **kw):
        if args[0] == "POST":
            raise RuntimeError("synthetic issuance failure")
        return send(*args, **kw)

    reconciler.forge.call.side_effect = fail
    for elapsed in (0, 900, 3599, 3600, 7200, 10800):
        health.tick(private, 3300, NOW + elapsed)
        assert health.read_status(private)["failures"] == 1 + elapsed // 3600
        assert cast(Mock, health.alert_owner).call_count == int(elapsed >= 7200)


def test_owner_notification_dedupes_a_preexisting_open_issue(sandbox, monkeypatch):
    private, reconciler, _, _ = sandbox
    directory = private / "team"
    (directory / team.POLICY).write_text("{}")
    description = "<!-- campo-access-check:agent -->"
    api = Mock()
    api.object.side_effect = lambda path: (
        {"user": {"id": "owner"}}
        if path.endswith("get-session")
        else {"description": description, "assigneeUserId": "owner"}
    )
    api.call.side_effect = [
        [{"description": description, "status": "todo"}],
        [],
        {"id": "new-issue"},
    ]
    monkeypatch.setattr(team, "paperclip_owner", Mock(return_value=api))
    # Exercise the actual implementation, rather than the timer fixture's spy.
    alert = REAL_ALERT
    alert(directory, reconciler.e)
    assert api.call.call_count == 1
    alert(directory, reconciler.e)
    assert api.call.call_args.args[1]["assigneeUserId"] == "owner"
    assert description in api.call.call_args.args[1]["description"]


REAL_ALERT = health.alert_owner


def test_kill_switch_removes_only_access_timer_and_preserves_report(
    sandbox, monkeypatch
):
    private, _, _, _ = sandbox
    units = private / "systemd"
    units.mkdir()
    delivery = units / "campo-delivery-reconcile.timer"
    delivery.touch()
    calls = []

    def run(*args, **kwargs):
        calls.append(args)
        if args[1] == "tee":
            Path(args[2]).write_text(kwargs["data"])
        if args[1] == "rm":
            for path in args[3:]:
                Path(path).unlink()

    monkeypatch.setattr(install, "run", run)
    health.apply(private, 3300, units)
    service = (units / health.SERVICE).read_text()
    assert f"User={getpass.getuser()}" in service
    assert f"Environment=CAMPO_GUEST_HOME={private.parent}" in service
    assert "EnvironmentFile" not in service
    assert "OnUnitActiveSec=15min" in (units / health.TIMER).read_text()
    health.tick(private, 3300, NOW)
    policy = private / "team" / repository_access.FILE
    policy.write_text(
        json.dumps(
            {
                **json.loads(policy.read_text()),
                **forge_access_config.parse({"access": {"self_heal": False}}),
            }
        )
    )
    health.apply(private, 3300, units)
    assert ("sudo", "systemctl", "stop", health.TIMER, health.SERVICE) in calls
    assert list(units.iterdir()) == [delivery]
    assert health.read_status(private)["state"] == "ok"
    assert health.read_status(private)["enabled"] is False
    health.tick(private, 3300, NOW + 900)
    assert health.read_status(private)["checked_at"] == NOW
