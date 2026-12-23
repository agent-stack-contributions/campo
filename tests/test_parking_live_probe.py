"""The live parking checks with fake Docker and socket."""

from __future__ import annotations

import json
import socket
import subprocess
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest

from control_plane.sandbox import capacity, team, worker_runtime
from qualification.probes import parking_live as probe

UIDS = range(11001, 11010)
PINNED = 11009


class Guest:
    """Container states plus the parking files the real control plane writes."""

    def __init__(self, home: Path) -> None:
        self.home = home
        self.team = home / "private" / "team"
        self.team.mkdir(parents=True)
        (home / "stack" / "paperclip").mkdir(parents=True)
        rows = [
            team.slot_entry((uid, 18000 + uid - 11000, 19000 + uid - 11000))
            for uid in UIDS
        ]
        (self.team / team.REGISTRY).write_text(json.dumps(rows))
        self.states = {f"slot-{uid}": "running healthy" for uid in UIDS}
        self.zulip = "healthy"
        self.image = "sha256:new"
        self.health = True
        self.meminfo = home / "meminfo"
        self.memory(1000)
        self.policy(True)

    def policy(self, enabled: bool) -> None:
        value = {"enabled": enabled, "idle_minutes": 15, "pinned_ports": [18009]}
        (self.team / worker_runtime.PARKING).write_text(json.dumps(value))

    def memory(self, mib: int) -> None:
        self.meminfo.write_text(f"MemAvailable: {mib * 1024} kB\n")

    def park(self, *uids: int) -> None:
        for uid in uids:
            self.states[f"slot-{uid}"] = "exited "
            worker_runtime.mark(self.home / "private", uid, stopped=True)

    def wake(self, uid: int) -> None:
        self.states[f"slot-{uid}"] = "running healthy"
        worker_runtime.mark(self.home / "private", uid, stopped=False)

    def run(self, argv: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
        code, out = 0, ""
        if "exec" in argv:
            code = 0 if self.health else 1
        elif "config" in argv:
            services = {name: {"image": "hermes"} for name in self.states}
            out = json.dumps({"services": services})
        elif "--quiet" in argv:
            out = "container"
        elif "ps" in argv:
            out = self.states.get(argv[-1], "")
        elif argv[1:3] == ["image", "inspect"]:
            out = "sha256:new"
        elif "{{.Image}}" in argv:
            out = self.image
        else:
            out = self.zulip
        return subprocess.CompletedProcess(argv, code, out, "")

    def sandbox(self, pause: Callable[[float], None] = lambda _: None) -> probe.Sandbox:
        return probe.Sandbox(self.home, self.run, pause, self.meminfo)


@pytest.fixture
def guest(tmp_path, monkeypatch):
    # A Unix socket path is limited to about 100 bytes, which an absolute
    # tmp_path can exceed. Keep every guest path relative.
    monkeypatch.chdir(tmp_path)
    return Guest(Path())


def check(capsys, sandbox, *argv):
    code = probe.main(list(argv), sandbox)
    return code, json.loads(capsys.readouterr().out)


@contextmanager
def capacity_socket(guest: Guest, answer: bytes = b"ready\n") -> Iterator[list[str]]:
    requests: list[str] = []
    server = socket.socket(socket.AF_UNIX)
    server.bind(str(guest.team / team.CAPACITY_SOCKET))
    server.listen(16)

    def serve() -> None:
        while True:
            connection, _ = server.accept()
            with connection:
                line = connection.recv(64).decode()
                if not line:
                    return
                verb, port = line.split()
                requests.append(verb)
                uid = 11000 + int(port) % 1000
                if answer == b"ready\n":
                    guest.wake(uid)
                    guest.states[f"slot-{uid}-dashboard"] = "running "
                connection.sendall(answer)

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    try:
        yield requests
    finally:
        # An empty request ends the loop. macOS can't shut down a listening socket.
        with socket.socket(socket.AF_UNIX) as stop:
            stop.connect(server.getsockname())
        thread.join(5)
        server.close()


def test_probe_uses_the_control_plane_names_and_compose_command(guest):
    """A renamed file or changed Compose flag must fail here, not in the guest."""
    calls = []

    def run(argv, cwd):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, "", "")

    sandbox = probe.Sandbox(guest.home, run)
    sandbox.compose("ps")
    assert calls[0] == [*capacity.compose_command(sandbox.project), "ps"]
    source = Path(probe.__file__).read_text()
    for name in (
        team.POLICY,
        team.REGISTRY,
        team.CAPACITY_SOCKET,
        capacity.RETIRED,
        worker_runtime.STATE,
        worker_runtime.PARKING,
    ):
        assert f'"{name}"' in source


def test_parks_waits_and_measures_freed_memory(guest, capsys):
    def pause(_):
        guest.park(11001)
        guest.memory(1306)

    sandbox = guest.sandbox(pause)
    code, report = check(capsys, sandbox, "parks", "--worker", "slot-11001")
    assert (code, report["freed_mib"]) == (0, 306)


def test_parks_fails_when_memory_does_not_return(guest, capsys):
    sandbox = guest.sandbox(lambda _: guest.park(11001))
    code, report = check(capsys, sandbox, "parks", "--worker", "slot-11001")
    assert (code, report["result"]) == (1, "fail")


@pytest.mark.parametrize(("uid", "enabled"), [(PINNED, True), (11001, False)])
def test_parks_is_not_run_when_the_worker_cannot_park(guest, capsys, uid, enabled):
    guest.policy(enabled)
    code, report = check(capsys, guest.sandbox(), "parks", "--worker", f"slot-{uid}")
    assert (code, report["result"]) == (probe.NOT_READY, "not run")


@pytest.mark.parametrize(
    ("name", "content"),
    [
        ("hermes-runtimes.json", [{"adminTokenFile": "dashboard-abc"}]),
        ("hermes-runtimes.json", [{}]),
        ("hermes-parking.json", {"enabled": True, "pinned_ports": []}),
        ("hermes-runtime-state.json", []),
    ],
)
def test_malformed_state_is_reported_as_not_run(guest, capsys, name, content):
    (guest.team / name).write_text(json.dumps(content))
    code, report = check(capsys, guest.sandbox(), "parks", "--worker", "slot-11001")
    assert (code, report["result"]) == (probe.NOT_READY, "not run")


def test_parked_needs_the_record_and_a_stopped_container(guest, capsys):
    guest.park(11001)
    argv = ("parked", "--worker", "slot-11001")
    assert check(capsys, guest.sandbox(), *argv)[0] == 0
    guest.states["slot-11001"] = "running healthy"
    assert check(capsys, guest.sandbox(), *argv)[0] == 1


@pytest.mark.parametrize(
    ("image", "health", "code"),
    [("sha256:new", True, 0), ("sha256:old", True, 1), ("sha256:new", False, 1)],
)
def test_wakes_needs_health_and_the_current_image(guest, capsys, image, health, code):
    guest.park(11001)
    guest.image, guest.health = image, health
    # Wake on the first poll, as a dispatched run would. A negative wait fails
    # an unhealthy worker without sleeping.
    sandbox = guest.sandbox(lambda _: guest.wake(11001))
    wait = "60" if health else "-1"
    argv = ("wakes", "--worker", "slot-11001", "--wait", wait)
    assert check(capsys, sandbox, *argv)[0] == code


def test_dashboard_request_starts_a_parked_worker(guest, capsys):
    guest.park(11001)
    with capacity_socket(guest) as requests:
        code, _ = check(capsys, guest.sandbox(), "dashboard", "--worker", "slot-11001")
    assert (code, requests) == (0, ["admin"])


@pytest.mark.parametrize(("answer", "code"), [(b"ready\n", 0), (b"unavailable\n", 1)])
def test_burst_ensures_eight_parked_workers(guest, capsys, answer, code):
    uids = range(11001, 11001 + probe.BURST)
    guest.park(*uids)
    argv = [part for uid in uids for part in ("--worker", f"slot-{uid}")]
    with capacity_socket(guest, answer) as requests:
        assert check(capsys, guest.sandbox(), "burst", *argv)[0] == code
    assert requests == ["ensure"] * probe.BURST


def test_pinned_workers_must_be_running(guest, capsys):
    assert check(capsys, guest.sandbox(), "pinned")[0] == 0
    guest.park(PINNED)
    assert check(capsys, guest.sandbox(), "pinned")[0] == 1


def test_awake_requires_every_worker_and_on_request_dashboards(guest, capsys):
    assert check(capsys, guest.sandbox(), "awake")[0] == probe.NOT_READY
    guest.policy(False)
    # A slot with no agent has no gateway, but its container is still back.
    guest.health = False
    assert check(capsys, guest.sandbox(), "awake")[0] == 0
    assert check(capsys, guest.sandbox(), "awake", "--dashboards")[0] == 1
    guest.park(11002)
    assert check(capsys, guest.sandbox(), "awake")[0] == 1
