"""Exercise the drain policy against a fake Paperclip live-runs API."""

import json
import re
import subprocess
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from control_plane.sandbox import cli, drain_guest
from control_plane.sandbox.vm import DrainOptions


@pytest.fixture
def paperclip():
    seen: list[str] = []
    responses: list[object] = [[]]

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            assert self.path == "/api/auth/sign-in/email"
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            assert body == {"email": "owner@example.test", "password": "fake-password"}
            seen.append(self.path)
            self.send_response(200)
            self.send_header("Set-Cookie", "session=fixture; Path=/; HttpOnly")
            self.end_headers()
            self.wfile.write(b"{}")

        def do_GET(self):
            assert self.headers["Cookie"] == "session=fixture"
            seen.append(self.path)
            if self.path == "/api/companies":
                result: object = [{"id": "first"}, {"id": "second"}]
            elif self.path == "/api/companies/first/live-runs":
                result = []
            else:
                assert self.path == "/api/companies/second/live-runs"
                result = responses.pop(0) if len(responses) > 1 else responses[0]
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps(result).encode())

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever)
        thread.start()
        try:
            yield server.server_port, seen, responses
        finally:
            server.shutdown()
            thread.join()


@pytest.fixture
def sandbox(tmp_path, monkeypatch, paperclip):
    port, _, _ = paperclip
    password = tmp_path / "password"
    password.write_text("fake-password")
    now = [0.0]

    def sleep(seconds):
        now[0] += seconds

    monkeypatch.setattr(
        drain_guest, "time", SimpleNamespace(monotonic=lambda: now[0], sleep=sleep)
    )
    lab = cli.Sandbox("limactl", tmp_path, "campo-work")

    def guest(*args, data):
        assert args[:3] == ("python3", "-u", "-")
        try:
            drain_guest.drain(port, password, int(args[5]))
        except drain_guest.DrainError as error:
            raise subprocess.CalledProcessError(1, args) from error

    command = Mock(side_effect=guest)
    monkeypatch.setattr(lab, "guest", command)
    return lab, command


def test_drains_every_company(sandbox, paperclip):
    lab, _ = sandbox
    _, seen, responses = paperclip
    responses[:] = [[{"id": "job"}], []]
    lab.quiesce()
    assert seen == [
        "/api/auth/sign-in/email",
        "/api/companies",
        "/api/companies/first/live-runs",
        "/api/companies/second/live-runs",
        "/api/companies",
        "/api/companies/first/live-runs",
        "/api/companies/second/live-runs",
    ]


@pytest.mark.parametrize("result", [[{"id": "job"}], {"unexpected": []}])
def test_refuses_unconfirmed_drain(sandbox, paperclip, result):
    lab, _ = sandbox
    _, seen, responses = paperclip
    responses[:] = [result]
    lab.drain_options = DrainOptions(timeout=3)
    with pytest.raises(RuntimeError, match="Sandbox left running"):
        lab.quiesce()
    assert "/api/companies/second/live-runs" in seen


def test_force_bypasses_drain(sandbox, paperclip, capsys, monkeypatch):
    lab, command = sandbox
    _, seen, responses = paperclip
    responses[:] = [[{"id": "job"}]]
    monkeypatch.setattr(
        sys,
        "argv",
        ["campo", "sandbox", "stop", "work", "--drain-timeout", "3", "--force"],
    )
    monkeypatch.setattr(cli, "operate", lambda _, args: cli.dispatch(lab, args))
    lab.state.touch()
    mock_stop = Mock(side_effect=lab.quiesce)
    monkeypatch.setattr(lab, "stop", mock_stop)
    cli.main()
    mock_stop.assert_called_once()
    assert lab.drain_options == DrainOptions(timeout=3, force=True)
    assert not seen
    command.assert_not_called()
    assert "active work may be interrupted" in capsys.readouterr().out


@pytest.mark.parametrize("fail", [False, True])
def test_stops_services_in_order_and_restores_them(tmp_path, monkeypatch, fail):
    marker = tmp_path / "quiesced-containers.json"
    monkeypatch.setattr(
        drain_guest, "containers", lambda service: ["db"] if service == "db" else []
    )
    monkeypatch.setattr(drain_guest, "gateways", lambda: ["gateway"])
    monkeypatch.setattr(drain_guest, "dashboards", lambda: ["dashboard"])
    monkeypatch.setattr(drain_guest, "relays", lambda: ["relay", "relay-server"])
    calls = []

    def docker(action, *args, **kwargs):
        calls.append((action, args[-1]))
        assert marker.is_file()
        if fail and calls[-1] == ("stop", "db"):
            raise subprocess.CalledProcessError(1, args)

    monkeypatch.setattr(drain_guest, "docker", docker)
    if fail:
        with pytest.raises(subprocess.CalledProcessError):
            drain_guest.stop_services(marker, "server")
    else:
        drain_guest.stop_services(marker, "server")
        assert marker.is_file()
        drain_guest.resume(marker)
    assert calls == [
        ("stop", "server"),
        ("stop", "dashboard"),
        ("stop", "relay-server"),
        ("stop", "gateway"),
        ("stop", "db"),
        ("start", "db"),
        ("start", "server"),
        ("start", "gateway"),
        ("start", "relay-server"),
        ("start", "dashboard"),
    ]
    assert not marker.exists()


def test_relay_containers_are_found_by_their_own_service_names(monkeypatch):
    # Both halves carry the slot's uid, so one pattern finds them without the
    # drain having to read the split-zone inventory.
    seen: list[str] = []

    def fake_service_containers(pattern: str) -> list[str]:
        seen.append(pattern)
        return ["relay", "relay-server"]

    monkeypatch.setattr(drain_guest, "service_containers", fake_service_containers)
    assert drain_guest.relays() == ["relay", "relay-server"]
    (pattern,) = seen
    assert re.fullmatch(pattern, "slot-11002-relay")
    assert re.fullmatch(pattern, "slot-11002-relay-server")
    assert not re.fullmatch(pattern, "slot-11002")
    assert not re.fullmatch(pattern, "slot-11002-dashboard")


def test_fresh_guest_without_docker_or_password_skips_drain(tmp_path, monkeypatch):
    monkeypatch.setattr(drain_guest, "DOCKER_BIN", tmp_path / "missing-docker")
    password_file = tmp_path / "paperclip-password"
    # Fresh VM: neither Docker nor Paperclip password exists yet.
    drain_guest.main("quiesce", password_file, 15)
    # Installed sandbox with missing Docker must still fail closed.
    password_file.write_text("fixture-password\n")
    with pytest.raises(SystemExit, match="Could not verify"):
        drain_guest.main("quiesce", password_file, 15)


def test_drain_retries_http_429_within_deadline(tmp_path, monkeypatch):
    import time

    password_file = tmp_path / "paperclip-password"
    password_file.write_text("pw\n")
    sleeps: list[float] = []
    calls = 0

    class StubPaperclip:
        def __init__(self, port, deadline):
            pass

        def call(self, path, body=None):
            nonlocal calls
            if path == "/api/auth/sign-in/email":
                calls += 1
                if calls == 1:
                    raise drain_guest.RateLimitError("HTTP 429", 3.0)
                return {}
            return []

    monkeypatch.setattr(drain_guest, "Paperclip", StubPaperclip)
    monkeypatch.setattr(time, "sleep", sleeps.append)
    drain_guest.drain(12345, password_file, 10)
    assert calls == 2
    assert sleeps == [3.0]

    # When deadline is exhausted during retry loop, drain stops cleanly with HTTP 429.
    class Always429:
        def __init__(self, port, deadline):
            pass

        def call(self, path, body=None):
            raise drain_guest.RateLimitError("HTTP 429", 10.0)

    clock = iter([0.0, 1.0, 12.0])
    sleeps.clear()
    monkeypatch.setattr(drain_guest, "Paperclip", Always429)
    monkeypatch.setattr(time, "monotonic", lambda: next(clock))
    with pytest.raises(drain_guest.RateLimitError, match="429"):
        drain_guest.drain(12345, password_file, 1)
    assert not sleeps
