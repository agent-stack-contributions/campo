"""Regression tests for the CAM-832 review fixes."""

import pytest

from control_plane.clients import paperclip as pc
from control_plane.routing import config as routing_config
from control_plane.routing import pauses, recovery, router
from tests import test_routing_config as config_tests
from tests import test_routing_router as routing_tests


def test_recovery_config_defaults_and_off_switch(tmp_path):
    assert config_tests.parsed(tmp_path)["recovery"] is True
    result = config_tests.parsed(tmp_path, {**config_tests.BLOCK, "recovery": False})
    assert result["recovery"] is False


def test_recovery_config_rejects_a_non_boolean_switch(tmp_path):
    with pytest.raises(ValueError, match=r"routing.recovery must be true or false"):
        config_tests.parsed(tmp_path, {**config_tests.BLOCK, "recovery": "no"})


@pytest.mark.parametrize("owner", [True, False])
def test_paperclip_from_env_preserves_the_inner_owner_marking(monkeypatch, owner):
    def inner_call(*args, **kwargs):
        return {"ok": True}

    inner = pc._OwnerCaller(inner_call, owner=owner)
    monkeypatch.setenv("PAPERCLIP_API_URL", "http://paperclip.test")
    monkeypatch.setenv("PAPERCLIP_OWNER_EMAIL", "owner@example.test")
    monkeypatch.setenv("PAPERCLIP_OWNER_PASSWORD", "pw")
    monkeypatch.setattr(pc, "paperclip_owner", lambda *args, **kwargs: inner)

    call = pc.paperclip_from_env()

    assert isinstance(call, pc._OwnerCaller)
    assert call.board_owner is owner
    assert call("/api/companies") == {"ok": True}


def test_recovery_off_switch_flows_through_parsed_config(tmp_path, monkeypatch):
    names = ("a", "b", "c")
    catalog = {
        name: {"name": name, "port": 19439, "api_key_file": f"{name}.key"}
        for name in names
    }
    for name in names:
        (tmp_path / f"{name}.key").write_text("fixture")
    routing = routing_config.parse(
        {
            "enabled": True,
            "pools": {"engineer": {"models": list(names)}},
            "recovery": False,
        },
        catalog,
        {"lead"},
        tmp_path,
    )
    assert routing is not None
    run = routing_tests.limit_run("id-tarik")
    run["issueId"] = "issue-CAM-1"
    held = routing_tests.ticket(
        status="blocked",
        assigneeAgentId="id-tarik",
        executionRunId=run["id"],
        activeRecoveryAction={"id": "action-1"},
    )
    desk = routing_tests.Desk(routing_tests.TEAM, [held], [run])
    owner = pc._OwnerCaller(desk, owner=True)
    monkeypatch.setattr(pauses, "reconcile_pauses", lambda *args, **kwargs: {})
    seen = []
    real_reconcile = recovery.reconcile_limits

    def record_reconcile(*args, **kwargs):
        seen.append(kwargs.get("enabled"))
        return real_reconcile(*args, **kwargs)

    monkeypatch.setattr(recovery, "reconcile_limits", record_reconcile)
    assert (
        router.run(
            desk,
            router.Place("co", routing_tests.LEAD),
            routing,
            routing_tests.NOW,
            board_owner=owner,
        )
        == {}
    )
    assert seen == [False]
    assert desk.writes == []
    assert desk.issues["issue-CAM-1"]["activeRecoveryAction"] is not None
