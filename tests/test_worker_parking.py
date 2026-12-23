"""Exercise the worker parking policy at guest and board boundaries."""

import json
from pathlib import Path
from unittest.mock import Mock

import pytest

from control_plane.sandbox import (
    approvals,
    board,
    board_chat,
    cache,
    cli,
    dashboard_lease,
    guest,
    install,
    install_time,
    lifecycle,
    release,
    services,
    settings,
    team,
    upgrade,
    worker_parking,
    worker_runtime,
    zone_placement,
)
from tests.test_sandbox_model_selection import managed_agent

ROOT = Path(__file__).resolve().parents[1]
SLOT = (11001, 18642, 18643)
ON = {"enabled": True, "warm": 4, "idle_minutes": 15}


@pytest.mark.parametrize(("memory", "warm"), [(16, 2), (17, 4), (24, 4), (25, 6)])
def test_settings(tmp_path, monkeypatch, memory, warm):
    path = tmp_path / "sandbox.yml"
    path.write_text(
        (ROOT / "examples/sandbox/local-model.yml").read_text()
        + f"\nvm: {{memory_gib: {memory}}}\n"
    )
    desired = settings.load(path, default_revision=lambda: "a" * 40)
    assert desired["worker_parking"] == {
        "enabled": True,
        "warm": warm,
        "idle_minutes": 15,
        "automatic": True,
    }
    exported = tmp_path / "exported.yml"
    exported.write_text(settings.document(settings.export(desired)))
    assert (
        settings.load(exported, default_revision=lambda: "a" * 40)["worker_parking"]
        == desired["worker_parking"]
    )
    legacy = desired.copy()
    del legacy["worker_parking"]
    upgrade.check_legacy(settings.applied(legacy), desired)
    lab = cli.Sandbox("limactl", tmp_path, "campo-test")
    sent = Mock()
    monkeypatch.setattr(lab, "guest", sent)
    lab.manage(desired | {"ports": {"paperclip": 3100}}, "model")
    assert (
        json.loads(sent.call_args.kwargs["data"])["worker_parking"]
        == desired["worker_parking"]
    )


@pytest.mark.parametrize(
    "value",
    [{"warm": True}, {"warm": -1}, {"idle_minutes": 0}, {"enabled": 1}, {"pins": []}],
)
def test_invalid_policy(value):
    with pytest.raises(ValueError, match="worker_parking"):
        worker_parking.parse({"worker_parking": value}, 16, managed=True)


@pytest.fixture
def marker(tmp_path):
    directory = tmp_path / "team"
    settings.atomic_json(directory / team.REGISTRY, [team.slot_entry(SLOT)])
    worker_parking.refresh(tmp_path, policy=ON)
    return directory / worker_runtime.PARKING


def test_overrides():
    assert worker_parking.parse({}, 8, managed=False) == {}
    conf = {"worker_parking": {"enabled": False, "warm": 0}}
    assert worker_parking.parse(conf, 25, managed=True)["worker_parking"] == {
        "enabled": False,
        "warm": 0,
        "idle_minutes": 15,
    }


def test_running_image_must_match_published_inputs(tmp_path, monkeypatch):
    directory = tmp_path / "team"
    directory.mkdir()
    request = worker_parking.parse(
        {"worker_parking": {"enabled": True}}, 8, managed=True
    )
    marker = directory / worker_runtime.PARKING
    digest = "sha256:" + "a" * 64
    pins = {
        "CAMPO_PAPERCLIP_REPORTING_LINE_IMAGE": digest,
        "CAMPO_PAPERCLIP_REPORTING_LINE_PUBLISHED": "1",
        "CAMPO_PAPERCLIP_REPORTING_LINE_INPUTS": "old",
    }
    monkeypatch.setattr(cache, "build_pins", lambda _: pins)
    monkeypatch.setattr(cache, "image_input_digest", lambda *_: "current")
    monkeypatch.setattr(services, "container", lambda *_: "server-id")
    inspect = Mock(side_effect=["other", digest])
    monkeypatch.setattr(services, "docker", inspect)
    with pytest.raises(RuntimeError, match="published"):
        worker_parking.finish(tmp_path, request)
    assert not json.loads(marker.read_text())["enabled"]
    inspect.assert_not_called()
    pins["CAMPO_PAPERCLIP_REPORTING_LINE_INPUTS"] = "current"
    with pytest.raises(RuntimeError, match="sandbox pin"):
        worker_parking.finish(tmp_path, request)
    assert not json.loads(marker.read_text())["enabled"]
    worker_parking.finish(tmp_path, request)
    assert json.loads(marker.read_text())["enabled"]
    inspect.assert_called_with("inspect", "--format", "{{.Image}}", "server-id")


def test_upgrade_backfills_or_disables(tmp_path, marker, monkeypatch):
    settings.atomic_json(
        tmp_path / worker_parking.PROFILES, {"head": "old", "gone": "old"}
    )
    api = Mock()
    api.object.side_effect = [
        {},
        managed_agent("head", "Head") | {"status": "idle"},
        {"status": "terminated"},
    ]
    monkeypatch.setattr(team, "paperclip_owner", lambda *_: api)
    monkeypatch.setattr(worker_parking, "require_image", Mock())
    with pytest.raises(RuntimeError, match="head"):
        worker_parking.finish(tmp_path, {"worker_parking": ON})
    assert not json.loads(marker.read_text())["enabled"]
    worker_parking.finish(tmp_path, {"worker_parking": ON})
    assert json.loads(marker.read_text()) == ON | {"pinned_ports": [SLOT[1]]}


def test_pin_before_wake_and_reconnect(tmp_path, marker, monkeypatch):
    agent = managed_agent("head", "Head")
    monkeypatch.setattr(install, "PRIVATE", tmp_path)
    monkeypatch.setattr(install, "STATE", tmp_path)
    worker_runtime.mark(tmp_path, SLOT[0], stopped=True)

    def protected(*_):
        assert not worker_runtime.can_park(tmp_path, *SLOT[:2])
        return True

    monkeypatch.setattr(
        worker_runtime, "worker_status", Mock(side_effect=["exited", "running healthy"])
    )
    monkeypatch.setattr(dashboard_lease, "compose", Mock())
    start = Mock(side_effect=protected)
    monkeypatch.setattr(worker_runtime, "start", start)
    monkeypatch.setattr(board_chat, "worker", protected)
    monkeypatch.setattr(board_chat, "connected", protected)
    board.connect_worker(marker.parent, agent, {})
    start.assert_called_once()
    worker_parking.retire(tmp_path, team.slot_entry(SLOT))
    board.connect_worker(marker.parent, agent, {})
    board.configure(False, {}, tmp_path)
    assert json.loads(marker.read_text())["pinned_ports"] == [SLOT[1]]


def test_zone_and_corrupt_pins(tmp_path, marker):
    zone_placement.record(marker.parent, SLOT[0], team.ZONE_RESEARCH)
    assert json.loads(marker.read_text())["pinned_ports"] == [SLOT[1]]
    zone_placement.record(marker.parent, SLOT[0], team.ZONE_PRIVATE)
    assert json.loads(marker.read_text())["pinned_ports"] == []
    settings.atomic_json(tmp_path / worker_parking.PINS, {"bad": True})
    with pytest.raises(ValueError, match="board pins"):
        worker_parking.refresh(tmp_path)
    assert not json.loads(marker.read_text())["enabled"]


def test_wake_budget(tmp_path, marker, monkeypatch):
    monkeypatch.setenv(install_time.ENV, "300")
    settings.atomic_json(
        tmp_path / "paperclip/site.compose.yaml",
        {"services": {f"slot-{11001 + i}": {} for i in range(3)}},
    )
    settings.atomic_json(
        marker.parent / team.REGISTRY,
        [team.slot_entry((11001 + i, 18642 + i * 2, 18643 + i * 2)) for i in range(3)],
    )
    for uid in range(11001, 11004):
        worker_runtime.mark(tmp_path, uid, stopped=True)
    monkeypatch.setattr(worker_runtime, "worker_status", Mock(return_value="exited"))
    with pytest.raises(RuntimeError, match=install_time.ENV):
        worker_parking.prepare(tmp_path, tmp_path, {})
    assert not json.loads(marker.read_text())["enabled"]


@pytest.mark.parametrize("mode", ["manual", "smart", "off"])
def test_guest_enables_only_after_apply_and_image_check(
    tmp_path, marker, monkeypatch, mode
):
    monkeypatch.setattr(install, "PRIVATE", tmp_path)
    monkeypatch.setattr(install, "STATE", tmp_path)
    monkeypatch.setattr(install, "require_guest", Mock())
    monkeypatch.setattr(install, "require_installed", Mock())
    monkeypatch.setattr(guest, "apply_sandbox", Mock())
    gate = Mock(side_effect=RuntimeError("wrong image"))
    monkeypatch.setattr(worker_parking, "require_image", gate)
    request = {"worker_parking": ON, "agent_approvals": mode}
    if mode == "off":
        with pytest.raises(RuntimeError, match="wrong image"):
            guest.main("model", request)
        assert not json.loads(marker.read_text())["enabled"]
        gate.side_effect = None
    guest.main("model", request)
    assert json.loads(marker.read_text())["enabled"] is (mode == "off")
    assert approvals.mode(tmp_path) == mode


@pytest.mark.parametrize("case", ["research", "unhealthy", "undeployed"])
def test_turn_off_leaves_repairs_for_deploy(tmp_path, marker, monkeypatch, case):
    if case != "undeployed":
        settings.atomic_json(
            tmp_path / "paperclip/site.compose.yaml", {"services": {"slot-11001": {}}}
        )
    if case == "research":
        zone_placement.record(marker.parent, SLOT[0], team.ZONE_RESEARCH)
    worker_runtime.mark(tmp_path, SLOT[0], stopped=True)
    status = Mock(return_value="running unhealthy")
    monkeypatch.setattr(worker_runtime, "worker_status", status)
    worker_parking.prepare(tmp_path, tmp_path, {})
    assert not worker_runtime.parked(tmp_path)
    assert status.call_count == int(case == "unhealthy")
    assert not json.loads(marker.read_text())["enabled"]


@pytest.mark.parametrize("explicit", [False, True])
def test_failed_first_install_image_check(tmp_path, monkeypatch, capsys, explicit):
    path = tmp_path / "sandbox.yml"
    base = (ROOT / "examples/sandbox/local-model.yml").read_text()
    path.write_text(base + ("\nworker_parking: {enabled: true}\n" if explicit else ""))
    desired = settings.load(path, default_revision=lambda: "a" * 40)
    lab = cli.Sandbox("limactl", tmp_path, "campo-test")
    settings.atomic_json(lab.pending, {"mode": "install", "target": desired})
    (tmp_path / "team").mkdir()
    monkeypatch.setattr(
        worker_parking, "require_image", Mock(side_effect=RuntimeError("no build"))
    )
    if not explicit:
        # Finishing without an error lets apply publish and remove the journal.
        worker_parking.finish(tmp_path, desired)
        assert "worker parking is left off: no build" in capsys.readouterr().err
    else:
        with pytest.raises(RuntimeError, match="no build"):
            worker_parking.finish(tmp_path, desired)
        assert lifecycle.pending_target(lab, "install", {}, desired) == desired
        off = desired | {"worker_parking": {"enabled": False}}
        with pytest.raises(RuntimeError, match="original YAML"):
            lifecycle.pending_target(lab, "install", {}, off)
    marker = tmp_path / "team" / worker_runtime.PARKING
    assert json.loads(marker.read_text()) == {
        "enabled": False,
        "warm": desired["worker_parking"]["warm"],
        "idle_minutes": 15,
        "pinned_ports": [],
    }


@pytest.mark.parametrize(
    ("desired", "previous", "refused"),
    [
        ({}, None, False),
        ({"enabled": False}, None, False),
        ({"enabled": False}, {"enabled": False}, False),
        ({}, {}, True),
        ({"enabled": True}, None, True),
        ({"enabled": False}, {"enabled": True}, True),
    ],
)
def test_guest_without_parking(desired, previous, refused):
    def policy(conf):
        return worker_parking.parse({"worker_parking": conf}, 16, managed=True)

    old = {} if previous is None else policy(previous) | {"source": "/new"}
    # Only the previous release, "/new", can park. The target can't.
    supports = Mock(side_effect=lambda source, _: source == "/new")
    check = (release.check_optional_features, supports, "/old", policy(desired))
    if refused:
        with pytest.raises(RuntimeError, match="worker parking"):
            check[0](*check[1:], old, {})
    else:
        check[0](*check[1:], old, {})


def test_default_never_turned_on_by_an_old_release():
    default = worker_parking.parse({}, 16, managed=True)
    supports = Mock(return_value=False)
    release.check_optional_features(
        supports, "/old", default, default | {"source": "/old"}, {}
    )


def test_left_off_default_wakes_parked_workers(tmp_path, monkeypatch):
    (tmp_path / "team").mkdir()
    worker_runtime.mark(tmp_path, SLOT[0], stopped=True)
    monkeypatch.setattr(
        worker_parking, "require_image", Mock(side_effect=RuntimeError("no build"))
    )
    wake = Mock()
    monkeypatch.setattr(dashboard_lease, "clear_profiles_and_wake", wake)
    worker_parking.finish(tmp_path, worker_parking.parse({}, 16, managed=True))
    wake.assert_called_once_with(tmp_path, install.STATE)


@pytest.mark.parametrize("failure", ["require_image", "backfill"])
@pytest.mark.parametrize("wakes", [True, False])
def test_failed_turn_on_wakes_parked_workers(marker, monkeypatch, failure, wakes):
    private = marker.parent.parent
    worker_runtime.mark(private, SLOT[0], stopped=True)
    for step in ("require_image", "backfill"):
        error = RuntimeError("setup failed") if step == failure else None
        monkeypatch.setattr(worker_parking, step, Mock(side_effect=error))
    # A second failure must not hide the first one.
    wake = Mock(side_effect=None if wakes else RuntimeError("Could not wake slot"))
    monkeypatch.setattr(dashboard_lease, "clear_profiles_and_wake", wake)
    with pytest.raises(RuntimeError, match="setup failed"):
        worker_parking.finish(private, {"worker_parking": ON})
    wake.assert_called_once_with(private, install.STATE)
    assert not json.loads(marker.read_text())["enabled"]
