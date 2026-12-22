"""Exercise capacity requests with real file locks and a fake Docker runner."""

import io
import json
import stat
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock

import pytest

from control_plane.sandbox import (
    approvals,
    capacity,
    dashboard_lease,
    install_time,
    settings,
    team,
    worker_runtime,
    zone_placement,
)

SLOTS = [(11001 + i, 18642 + i * 2, 18643 + i * 2) for i in range(4)]


@pytest.fixture
def docker(tmp_path, monkeypatch):
    settings.atomic_json(
        tmp_path / "team" / team.REGISTRY, [team.slot_entry(slot) for slot in SLOTS]
    )
    run = Mock(return_value=subprocess.CompletedProcess([], 0, stdout=""))
    monkeypatch.setattr(subprocess, "run", run)
    return run


def policy(root, **values):
    settings.atomic_json(
        root / "team" / worker_runtime.PARKING,
        {"enabled": True, "pinned_ports": [], **values},
    )


def test_integer_and_admin(tmp_path, docker, monkeypatch, capsys):
    grow = Mock()
    monkeypatch.setattr(capacity, "grow", grow)
    capacity.respond(tmp_path, tmp_path, "5\n")
    grow.assert_called_once_with(tmp_path, tmp_path, Path.cwd(), 5)
    monkeypatch.setattr(sys, "stdin", io.StringIO())
    idle = Mock()
    monkeypatch.setattr(dashboard_lease, "stop_idle", idle)
    capacity.note_retiring(tmp_path, SLOTS[0], "old")
    worker_runtime.mark(tmp_path, 11001, stopped=True)
    capacity.respond(tmp_path, tmp_path, "admin 18643\n")
    assert capsys.readouterr().out == "ready\nready\n"
    assert not worker_runtime.parked(tmp_path)
    idle.assert_called_once_with(tmp_path, tmp_path, 11001, wait=True)
    commands = [call.args[0] for call in docker.call_args_list]
    assert [cmd[-1] for cmd in commands if "up" in cmd] == [
        "slot-11001",
        "slot-11001-dashboard",
    ]
    assert commands[1][-4:] == ["rm", "-f", "-s", "slot-11001-dashboard"]
    assert commands[2][commands[2].index("up") :][:3] == ["up", "-d", "--wait"]
    assert commands[2][-5:] == [
        "--no-deps",
        "--no-build",
        "--pull",
        "never",
        "slot-11001",
    ]
    assert not (tmp_path / "team" / worker_runtime.PARKING).exists()


@pytest.mark.parametrize(
    "line",
    [
        "ensure 18643",
        "park 1",
        "admin 18642",
        "ensure +18642",
        "park 18642 extra",
        "park 18_642",
    ],
)
def test_unknown_or_bad_request(tmp_path, docker, capsys, line):
    policy(tmp_path)
    capacity.respond(tmp_path, tmp_path, line + "\n")
    assert capsys.readouterr().out == "unavailable\n"
    docker.assert_not_called()


@pytest.mark.parametrize(
    "reason",
    [
        "missing",
        "disabled",
        "manual",
        "smart",
        "pinned",
        "research",
        "retired",
        "bad pins",
    ],
)
def test_refuse_park(tmp_path, docker, capsys, reason):
    if reason != "missing":
        policy(tmp_path)
    if reason == "disabled":
        policy(tmp_path, enabled=False)
    elif reason in {"manual", "smart"}:
        approvals.save(tmp_path, reason)
    elif reason == "pinned":
        policy(tmp_path, pinned_ports=[18642])
    elif reason == "bad pins":
        policy(tmp_path, pinned_ports=["18642"])
    elif reason == "research":
        zone_placement.record(tmp_path / "team", 11001, team.ZONE_RESEARCH)
    elif reason == "retired":
        capacity.note_retiring(tmp_path, SLOTS[0], "old")
        capacity.respond(tmp_path, tmp_path, "ensure 18642\n")
        assert capsys.readouterr().out == "unavailable\n"
    capacity.respond(tmp_path, tmp_path, "park 18642\n")
    assert capsys.readouterr().out == "unavailable\n"
    docker.assert_not_called()
    assert not worker_runtime.parked(tmp_path)
    if reason == "missing":
        assert not (tmp_path / "team" / worker_runtime.PARKING).exists()


def test_lease_then_park_and_failed_wake(tmp_path, docker, capsys):
    policy(tmp_path)
    with dashboard_lease.held(tmp_path, tmp_path, 11001):
        docker.reset_mock()
        capacity.respond(tmp_path, tmp_path, "park 18642\n")
        assert capsys.readouterr().out == "unavailable\n"
        docker.assert_not_called()
    capacity.respond(tmp_path, tmp_path, "park 18642\n")
    assert capsys.readouterr().out == "ready\n"
    assert [call.args[0][-4:] for call in docker.call_args_list] == [
        ["stop", "--timeout", "90", name]
        for name in ("slot-11001-dashboard", "slot-11001")
    ]
    path = tmp_path / "team" / "hermes-runtime-state.json"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert json.loads(path.read_text()) == {"parked": [11001]}
    docker.side_effect = [
        subprocess.CompletedProcess([], 0, stdout="exited unhealthy\n"),
        None,
        subprocess.TimeoutExpired("up", 180),
    ]
    capacity.respond(tmp_path, tmp_path, "ensure 18642\n")
    assert capsys.readouterr().out == "unavailable\n"
    assert not worker_runtime.parked(tmp_path)
    assert "up" in docker.call_args.args[0]


def test_stop_failure_and_unhealthy_worker(tmp_path, docker, capsys):
    policy(tmp_path)
    docker.side_effect = [
        None,
        subprocess.CalledProcessError(1, "stop"),
        subprocess.CompletedProcess([], 0, stdout="running unhealthy"),
    ]
    capacity.respond(tmp_path, tmp_path, "park 18642\n")
    capacity.respond(tmp_path, tmp_path, "ensure 18642\n")
    assert capsys.readouterr().out == "unavailable\nunavailable\n"
    assert not worker_runtime.parked(tmp_path)
    assert docker.call_count == 3


def test_concurrent_starts(tmp_path, docker):
    lock = threading.Lock()
    running: set[str] = set()
    starts: list[str] = []
    active = 0
    peak = 0
    pair = threading.Barrier(2, timeout=5)

    def run(cmd, **kwargs):
        nonlocal active, peak
        worker = cmd[-1]
        with lock:
            if "ps" in cmd:
                status = "running healthy" if worker in running else ""
                return subprocess.CompletedProcess(cmd, 0, stdout=status)
            if "rm" in cmd:
                return subprocess.CompletedProcess(cmd, 0)
            assert "up" in cmd
            active += 1
            peak = max(active, peak)
            starts.append(worker)
        pair.wait()
        with lock:
            active -= 1
            running.add(worker)
        return subprocess.CompletedProcess(cmd, 0)

    docker.side_effect = run
    with ThreadPoolExecutor(max_workers=8) as pool:
        jobs = [
            pool.submit(worker_runtime.request, tmp_path, tmp_path, "ensure", port)
            for _, port, _ in SLOTS * 2
        ]
        for job in jobs:
            job.result(timeout=10)
    assert sorted(starts) == [f"slot-{uid}" for uid, _, _ in SLOTS]
    assert peak == 2


@pytest.mark.parametrize("data", [{}, [], {"parked": [True]}, {"parked": "11001"}])
def test_invalid_state_replies(tmp_path, docker, capsys, data):
    policy(tmp_path)
    settings.atomic_json(tmp_path / "team" / worker_runtime.STATE, data)
    for request in ("ensure 18642", "admin 18643", "park 18642"):
        capacity.respond(tmp_path, tmp_path, request + "\n")
        assert capsys.readouterr().out == "unavailable\n"
    docker.assert_not_called()


@pytest.mark.parametrize(
    "status", ["running unhealthy", "paused", "restarting", "running starting"]
)
def test_admin_can_repair(tmp_path, docker, monkeypatch, capsys, status):
    monkeypatch.setattr(sys, "stdin", io.StringIO())
    monkeypatch.setattr(dashboard_lease, "stop_idle", Mock())
    monkeypatch.setattr(worker_runtime.time, "sleep", Mock())
    docker.side_effect = [
        subprocess.CompletedProcess([], 0, stdout=status),
        subprocess.CompletedProcess([], 0, stdout="running healthy"),
        None,
    ]
    capacity.respond(tmp_path, tmp_path, "admin 18643\n")
    assert capsys.readouterr().out == "ready\n"
    assert docker.call_args.args[0][-1] == "slot-11001-dashboard"
    assert docker.call_count == (3 if status == "running starting" else 2)


def test_research_needs_redeploy(tmp_path, docker, capsys):
    zone_placement.record(tmp_path / "team", 11001, team.ZONE_RESEARCH)
    docker.return_value.stdout = "exited"
    capacity.respond(tmp_path, tmp_path, "ensure 18642\n")
    assert capsys.readouterr().out == "unavailable\n"
    assert docker.call_count == 1


def test_restore_approval_dashboard(tmp_path, docker, capsys):
    approvals.save(tmp_path, "manual")
    docker.return_value.stdout = "exited"
    capacity.respond(tmp_path, tmp_path, "ensure 18642\n")
    assert capsys.readouterr().out == "ready\n"
    assert [call.args[0][-1] for call in docker.call_args_list] == [
        "slot-11001",
        "slot-11001-dashboard",
    ] * 2
    assert "rm" in docker.call_args_list[1].args[0]


def test_queue_and_both_starts_share_socket_wait(tmp_path, docker, monkeypatch, capsys):
    monkeypatch.setattr(sys, "stdin", io.StringIO())
    monkeypatch.setattr(dashboard_lease, "stop_idle", Mock())
    monkeypatch.delenv(install_time.ENV, raising=False)
    clock = Mock(return_value=0)
    monkeypatch.setattr(install_time.time, "monotonic", clock)
    original = worker_runtime.start_limit

    def queued(private):
        clock.return_value += 80
        return original(private)

    monkeypatch.setattr(worker_runtime, "start_limit", queued)

    def run(cmd, **kwargs):
        assert clock.return_value + kwargs["timeout"] < install_time.current().capacity
        clock.return_value += min(kwargs["timeout"], 150 if "up" in cmd else 20)
        return subprocess.CompletedProcess(cmd, 0, stdout="exited")

    docker.side_effect = run
    capacity.respond(tmp_path, tmp_path, "admin 18643\n")
    assert capsys.readouterr().out == "ready\n"
    assert docker.call_args.kwargs["timeout"] == 29
    assert install_time.request_deadline.get() is None


def test_queued_hire_cannot_start_after_timeout(tmp_path, docker, monkeypatch, capsys):
    settings.atomic_json(
        tmp_path / "team" / team.POLICY, {"paperclipApiUrl": "http://localhost:9000"}
    )
    clock = Mock(return_value=0)
    monkeypatch.setattr(install_time.time, "monotonic", clock)

    def deploy(private, state, source, slot):
        clock.return_value = install_time.current().capacity
        worker_runtime.start(private, state, [f"slot-{slot[0]}"])

    monkeypatch.setattr(capacity, "deploy", deploy)
    capacity.respond(tmp_path, tmp_path, "5\n")
    assert capsys.readouterr().out == "unavailable\n"
    assert team.slots(tmp_path) == SLOTS
    docker.assert_not_called()
