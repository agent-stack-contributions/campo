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

from control_plane.sandbox import cli, drain_guest, drain_guest_common, shutdown, vm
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
            if self.path == "/api/instance/task-drain":
                result: object = {"draining": False, "activeRuns": 0, "pendingWakes": 0}
            elif self.path == "/api/companies":
                result = [{"id": "first"}, {"id": "second"}]
            elif self.path == "/api/companies/first/live-runs":
                result = []
            elif self.path == "/api/issues/issue-1":
                result = {"status": "cancelled"}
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

    fake_time = SimpleNamespace(monotonic=lambda: now[0], sleep=sleep)
    monkeypatch.setattr(drain_guest, "time", fake_time)
    monkeypatch.setattr(drain_guest_common, "time", fake_time)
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
    shutdown.quiesce(lab)
    assert seen == [
        "/api/auth/sign-in/email",
        "/api/instance/task-drain",
        "/api/companies",
        "/api/companies/first/live-runs",
        "/api/companies/second/live-runs",
        "/api/instance/task-drain",
        "/api/companies",
        "/api/companies/first/live-runs",
        "/api/companies/second/live-runs",
    ]


def test_drain_ignores_stale_queued_run_on_terminal_issue(sandbox, paperclip):
    lab, _ = sandbox
    _, seen, responses = paperclip
    responses[:] = [[{"id": "stale-run", "status": "queued", "issueId": "issue-1"}]]

    shutdown.quiesce(lab)

    assert "/api/issues/issue-1" in seen
    assert seen.count("/api/companies/second/live-runs") == 1


@pytest.mark.parametrize("result", [[{"id": "job"}], {"unexpected": []}])
def test_refuses_unconfirmed_drain(sandbox, paperclip, result):
    lab, _ = sandbox
    _, seen, responses = paperclip
    responses[:] = [result]
    lab.drain_options = DrainOptions(timeout=3)
    with pytest.raises(RuntimeError, match="Sandbox left running"):
        shutdown.quiesce(lab)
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
    mock_stop = Mock(side_effect=lambda: shutdown.quiesce(lab))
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
    monkeypatch.setattr(drain_guest_common, "DOCKER_BIN", tmp_path / "missing-docker")
    password_file = tmp_path / "paperclip-password"
    # Fresh VM: neither Docker nor Paperclip password exists yet.
    drain_guest.main("quiesce", password_file, 15)
    # Installed sandbox with missing Docker must still fail closed.
    password_file.write_text("fixture-password\n")
    with pytest.raises(SystemExit, match="Could not verify"):
        drain_guest.main("quiesce", password_file, 15)


def test_poweroff_accepts_ssh_disconnect_after_guest_stops(tmp_path, monkeypatch):
    now = [0.0]
    monkeypatch.setattr(
        vm,
        "time",
        SimpleNamespace(
            monotonic=lambda: now[0],
            sleep=lambda seconds: now.__setitem__(0, now[0] + seconds),
        ),
    )
    lab = cli.Sandbox("limactl", tmp_path, "campo-work")

    def guest(*args):
        assert args == ("sudo", "-n", "systemctl", "poweroff", "--no-block")
        raise subprocess.CalledProcessError(255, args)

    statuses = iter(["Running", "Stopped"])
    monkeypatch.setattr(lab, "guest", guest)
    monkeypatch.setattr(lab, "instance_status", lambda: next(statuses))
    lab.poweroff()
    assert now[0] == 2


def test_poweroff_fails_when_guest_stays_running_after_ssh_disconnect(
    tmp_path, monkeypatch
):
    now = [0.0]
    monkeypatch.setattr(
        vm,
        "time",
        SimpleNamespace(
            monotonic=lambda: now[0],
            sleep=lambda seconds: now.__setitem__(0, now[0] + seconds),
        ),
    )
    lab = cli.Sandbox("limactl", tmp_path, "campo-work")

    def guest(*args):
        raise subprocess.CalledProcessError(255, args)

    monkeypatch.setattr(lab, "guest", guest)
    monkeypatch.setattr(lab, "instance_status", lambda: "Running")
    with pytest.raises(RuntimeError, match="still shutting down"):
        lab.poweroff()
    assert now[0] >= 180


def test_poweroff_fails_on_other_guest_errors(tmp_path, monkeypatch):
    lab = cli.Sandbox("limactl", tmp_path, "campo-work")
    monkeypatch.setattr(
        lab, "guest", Mock(side_effect=subprocess.CalledProcessError(1, ["ssh"]))
    )
    status = Mock(return_value="Running")
    monkeypatch.setattr(lab, "instance_status", status)
    with pytest.raises(subprocess.CalledProcessError):
        lab.poweroff()
    status.assert_not_called()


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
            if path == "/api/instance/task-drain":
                return {"draining": False, "activeRuns": 0, "pendingWakes": 0}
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

    # Even with positive remaining time, retry_after >= remaining fails immediately.
    clock_short = iter([0.0, 5.0])
    sleeps.clear()
    monkeypatch.setattr(time, "monotonic", lambda: next(clock_short))
    with pytest.raises(drain_guest.RateLimitError, match="429"):
        drain_guest.drain(12345, password_file, 10)
    assert not sleeps


def test_drain_retry_delay_and_paperclip_http_429(tmp_path, monkeypatch):
    import threading
    import time
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    assert drain_guest.retry_delay([]) == drain_guest.SIGN_IN_DEFAULT_WAIT_SECONDS
    assert drain_guest.retry_delay([("Retry-After", "4")]) == 4.0
    assert (
        drain_guest.retry_delay([("X-Retry-After", "99")])
        == drain_guest.SIGN_IN_MAX_WAIT_SECONDS
    )
    assert (
        drain_guest.retry_delay([("Retry-After", "abc")])
        == drain_guest.SIGN_IN_DEFAULT_WAIT_SECONDS
    )
    assert (
        drain_guest.retry_delay([("Retry-After", "-1")])
        == drain_guest.SIGN_IN_DEFAULT_WAIT_SECONDS
    )

    password_file = tmp_path / "paperclip-password"
    password_file.write_text("pw\n")
    responses: list[tuple[int, list[tuple[str, str]], bytes]] = [
        (429, [("Retry-After", "3")], b"{}"),
        (429, [("X-Retry-After", "45")], b"{}"),
        (200, [], b"{}"),
    ]
    sleeps: list[float] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):  # noqa: A002
            return

        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            self.rfile.read(length)
            code, hdrs, raw = responses.pop(0)
            self.send_response(code)
            for k, v in hdrs:
                self.send_header(k, v)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):
            raw = b"[]"
            if self.path == "/api/instance/task-drain":
                raw = json.dumps(
                    {"draining": False, "activeRuns": 0, "pendingWakes": 0}
                ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    monkeypatch.setattr(time, "sleep", sleeps.append)
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        drain_guest.drain(httpd.server_port, password_file, 30)
        assert sleeps == [3.0, drain_guest.SIGN_IN_MAX_WAIT_SECONDS]

        responses[:] = [(429, [], b"{}")]
        api = drain_guest.Paperclip(httpd.server_port, time.monotonic() + 30)
        with pytest.raises(drain_guest.RateLimitError) as exc_info:
            api.call("/api/auth/sign-in/email", {"email": "a", "password": "b"})
        assert exc_info.value.retry_after == drain_guest.SIGN_IN_DEFAULT_WAIT_SECONDS
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_drain_status_timeout_reports_drain_timeout(tmp_path, monkeypatch):
    import time

    clock = {"now": 0.0}
    monkeypatch.setattr(time, "monotonic", lambda: clock["now"])
    monkeypatch.setattr(
        time, "sleep", lambda s: clock.__setitem__("now", clock["now"] + s)
    )
    pw = tmp_path / "paperclip-password"
    pw.write_text("synthetic")

    class DeadlineApi:
        def __init__(self, port, deadline):
            self.deadline = deadline

        def call(self, path, body=None, *, method=None):
            if self.deadline - clock["now"] <= 0:
                raise TimeoutError
            if path == "/api/auth/sign-in/email":
                return {}
            if path == "/api/instance/task-drain":
                return {"draining": False, "activeRuns": 1, "pendingWakes": 0}
            if path == "/api/companies":
                return [{"id": "c"}]
            return [{"id": "busy", "status": "running"}]

    monkeypatch.setattr(drain_guest, "Paperclip", DeadlineApi)
    with pytest.raises(drain_guest.DrainError, match="did not drain within 3 seconds"):
        drain_guest.drain(3100, pw, 3, check_agents=False, skip_runs=False)
