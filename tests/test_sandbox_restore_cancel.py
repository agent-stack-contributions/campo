"""A restore cancels live runs and never depends on Paperclip answering.

Covers INT-021 task 2: a live run is cancelled, a run that will not stop
does not block the restore, and a Paperclip that does not answer does
not block it either.
"""

import json
import subprocess
from collections.abc import Callable
from http.client import HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from types import SimpleNamespace
from typing import Any, ClassVar
from unittest.mock import Mock

import pytest

from control_plane.sandbox import (
    cli,
    drain_guest,
    lifecycle,
    settings,
    shutdown,
    update_idle,
    vm,
)


@pytest.fixture
def password_file(tmp_path):
    password = tmp_path / "paperclip-password"
    password.write_text("fake-password\n")
    return password


@pytest.fixture
def fake_clock(monkeypatch):
    now = [0.0]

    def sleep(seconds):
        now[0] += seconds

    monkeypatch.setattr(
        drain_guest, "time", SimpleNamespace(monotonic=lambda: now[0], sleep=sleep)
    )
    return now


class FakePaperclip:
    """Records cancels; live_runs_fn decides what each sweep returns."""

    live_runs_fn: ClassVar[Callable[[int], list[Any]]] = staticmethod(
        lambda call_count: []
    )
    calls: ClassVar[list[tuple[str, str | None]]] = []
    cancel_calls: ClassVar[list[str]] = []
    cancel_failures: ClassVar[dict[str, int]] = {}
    sign_in_error: ClassVar[Exception | None] = None
    sweep_count = 0

    def __init__(self, port, deadline):
        del port, deadline

    def call(self, path, body=None, *, method=None):
        type(self).calls.append((path, method))
        if path == "/api/auth/sign-in/email":
            error = type(self).sign_in_error
            if error is not None:
                raise error
            return {}
        if path == "/api/companies":
            return [{"id": "company"}]
        if path.endswith("/live-runs"):
            type(self).sweep_count += 1
            return type(self).live_runs_fn(type(self).sweep_count)
        if path.endswith("/cancel"):
            type(self).cancel_calls.append(path)
            if type(self).cancel_failures.get(path, 0) > 0:
                type(self).cancel_failures[path] -= 1
                raise RuntimeError(f"cancel failed for {path}")
            return {}
        raise AssertionError(path)


def reset_fake(
    monkeypatch, live_runs_fn=None, sign_in_error=None, cancel_failures=None
):
    FakePaperclip.calls = []
    FakePaperclip.cancel_calls = []
    FakePaperclip.cancel_failures = dict(cancel_failures or {})
    FakePaperclip.sweep_count = 0
    FakePaperclip.live_runs_fn = staticmethod(live_runs_fn or (lambda _count: []))
    FakePaperclip.sign_in_error = sign_in_error
    monkeypatch.setattr(drain_guest, "Paperclip", FakePaperclip)


def test_restore_cancels_a_live_run(password_file, fake_clock, monkeypatch, capsys):
    reset_fake(
        monkeypatch,
        live_runs_fn=lambda count: (
            [{"id": "run-1", "issueId": "issue-1"}] if count == 1 else []
        ),
    )
    drain_guest.cancel_live_runs(12345, password_file, 60)

    assert FakePaperclip.cancel_calls == ["/api/heartbeat-runs/run-1/cancel"]
    assert ("/api/heartbeat-runs/run-1/cancel", "POST") in FakePaperclip.calls
    assert "run-1" in capsys.readouterr().out


def test_restore_continues_when_a_run_will_not_stop(
    password_file, fake_clock, monkeypatch, capsys
):
    # Every sweep still shows the same run: cancel once, wait out the
    # deadline, then return instead of raising.
    reset_fake(
        monkeypatch,
        live_runs_fn=lambda _count: [{"id": "run-stuck", "issueId": "issue-1"}],
    )
    drain_guest.cancel_live_runs(12345, password_file, 3)

    assert FakePaperclip.cancel_calls == ["/api/heartbeat-runs/run-stuck/cancel"]
    assert "still has 1 live run" in capsys.readouterr().out


def test_restore_continues_when_paperclip_does_not_answer(
    password_file, fake_clock, monkeypatch, capsys
):
    reset_fake(monkeypatch, sign_in_error=ConnectionRefusedError("connection refused"))
    # Must not raise: the host powers off and applies the snapshot anyway.
    drain_guest.cancel_live_runs(12345, password_file, 60)

    assert FakePaperclip.cancel_calls == []
    assert "did not answer" in capsys.readouterr().out


def test_cancel_action_returns_when_docker_discovery_fails(password_file, monkeypatch):
    monkeypatch.setattr(drain_guest, "DOCKER_BIN", Path(__file__))
    monkeypatch.setattr(
        drain_guest,
        "containers",
        Mock(side_effect=subprocess.CalledProcessError(1, ["docker"])),
    )
    drain_guest.main("cancel", password_file, 60)


def test_cancel_action_cancels_through_main(password_file, monkeypatch, fake_clock):
    reset_fake(
        monkeypatch,
        live_runs_fn=lambda count: [{"id": "run-9"}] if count == 1 else [],
    )
    monkeypatch.setattr(drain_guest, "DOCKER_BIN", Path(__file__))
    monkeypatch.setattr(drain_guest, "containers", lambda service: ["server"])
    monkeypatch.setattr(drain_guest, "paperclip_port", lambda server: 12345)
    drain_guest.main("cancel", password_file, 60)

    assert FakePaperclip.cancel_calls == ["/api/heartbeat-runs/run-9/cancel"]


def test_cancel_uses_post_over_http(password_file):
    """The real client sends POST (not GET) to the cancel endpoint."""
    seen: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            return

        def do_POST(self):
            seen.append(f"POST {self.path}")
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"{}")

        def do_GET(self):
            seen.append(f"GET {self.path}")
            if self.path == "/api/companies":
                result: object = [{"id": "company"}]
            elif self.path.endswith("/live-runs"):
                result = (
                    [{"id": "run-http"}]
                    if "POST /api/heartbeat-runs/run-http/cancel" not in seen
                    else []
                )
            else:
                raise AssertionError(self.path)
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps(result).encode())

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        Thread(target=server.serve_forever, daemon=True).start()
        try:
            drain_guest.cancel_live_runs(server.server_port, password_file, 5)
        finally:
            server.shutdown()
            server.server_close()

    assert "POST /api/heartbeat-runs/run-http/cancel" in seen


def test_shutdown_for_restore_powers_off_despite_cancel_failure(tmp_path, monkeypatch):
    lab = cli.Sandbox("limactl", tmp_path, "campo-work")
    order: list[str] = []

    def _cancel_and_fail(*args, **kwargs):
        order.append("cancel")
        raise subprocess.CalledProcessError(1, ["python3"])

    monkeypatch.setattr(shutdown, "drain_command", Mock(side_effect=_cancel_and_fail))
    monkeypatch.setattr(lab, "poweroff", lambda: order.append("poweroff"))
    shutdown.shutdown_for_restore(lab)
    assert order == ["cancel", "poweroff"]


def test_shutdown_for_restore_ignores_drain_options(tmp_path, monkeypatch):
    lab = cli.Sandbox("limactl", tmp_path, "campo-work")
    seen: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    monkeypatch.setattr(
        shutdown, "drain_command", lambda *args, **kwargs: seen.append((args, kwargs))
    )
    monkeypatch.setattr(lab, "poweroff", Mock())
    # --force / a zero drain timeout must not skip cancelling on a restore.
    lab.drain_options = vm.DrainOptions(timeout=0, force=True)
    shutdown.shutdown_for_restore(lab)
    assert seen == [
        (
            (lab, "cancel", str(shutdown.RESTORE_CANCEL_WAIT_SECONDS)),
            {
                "timeout": shutdown.RESTORE_CANCEL_WAIT_SECONDS
                + shutdown.RESTORE_CANCEL_HOST_MARGIN_SECONDS
            },
        )
    ]


def test_shutdown_for_restore_passes_host_timeout_to_lab_run(tmp_path, monkeypatch):
    # The host Lima timeout must be wait + margin, not the 2700s default.
    # Stub lab.guest (not run_guest) so the real guest payload is exercised.
    lab = cli.Sandbox("limactl", tmp_path, "campo-work")
    seen: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    def fake_guest(*args, **kwargs):
        seen.append((args, kwargs))
        return b""

    monkeypatch.setattr(lab, "guest", fake_guest)
    monkeypatch.setattr(lab, "poweroff", Mock())
    shutdown.shutdown_for_restore(lab)
    assert seen
    args, kwargs = seen[0]
    assert args[:3] == ("python3", "-u", "-")
    assert args[3] == "cancel"
    assert args[5] == str(shutdown.RESTORE_CANCEL_WAIT_SECONDS)
    assert kwargs["data"] == update_idle.guest_payload()
    assert kwargs["timeout"] == (
        shutdown.RESTORE_CANCEL_WAIT_SECONDS
        + shutdown.RESTORE_CANCEL_HOST_MARGIN_SECONDS
    )
    assert kwargs["timeout"] < 2700


def test_recover_snapshot_uses_restore_shutdown_not_quiesce(
    tmp_path, monkeypatch, capsys
):
    lab = cli.Sandbox("limactl", tmp_path, "campo-test")
    settings.atomic_json(lab.state, {"revision": "b" * 40})
    settings.atomic_json(
        lab.pending, {"mode": "upgrade", "snapshot": "campo-" + "a" * 32}
    )
    monkeypatch.setattr(lab, "instance_status", lambda: "Running")
    shutdown_mock = Mock()
    monkeypatch.setattr(lifecycle, "shutdown_for_restore", shutdown_mock)
    monkeypatch.setattr(
        lifecycle, "shutdown_for_snapshot", Mock(side_effect=AssertionError("quiesce"))
    )
    monkeypatch.setattr(lab, "run", Mock())
    monkeypatch.setattr(lab, "boot", Mock())
    monkeypatch.setattr(lab, "resume", Mock())
    monkeypatch.setattr(lab, "check_ready", Mock())
    lifecycle.recover_snapshot(lab, "campo-" + "a" * 32)
    shutdown_mock.assert_called_once_with(lab)
    assert "work since the snapshot is discarded" in capsys.readouterr().out


def test_cancel_retried_after_first_post_fails(
    password_file, fake_clock, monkeypatch, capsys
):
    # First cancel POST fails, run stays live, second sweep retries and
    # succeeds; third sweep is empty. The failed attempt must not mark
    # the run cancelled.
    reset_fake(
        monkeypatch,
        live_runs_fn=lambda count: (
            [{"id": "run-1", "issueId": "issue-1"}] if count < 3 else []
        ),
        cancel_failures={"/api/heartbeat-runs/run-1/cancel": 1},
    )
    drain_guest.cancel_live_runs(12345, password_file, 10)

    assert FakePaperclip.cancel_calls == [
        "/api/heartbeat-runs/run-1/cancel",
        "/api/heartbeat-runs/run-1/cancel",
    ]
    assert "Could not cancel Paperclip run run-1" in capsys.readouterr().out


def _issue_lookup_api(error):
    """Stub api: queued run-1 needs an issue lookup, run-2 follows it."""

    class Stub:
        def call(self, path, body=None, *, method=None):
            if path == "/api/companies":
                return [{"id": "company"}]
            if path.endswith("/live-runs"):
                return [
                    {"id": "run-1", "status": "queued", "issueId": "issue-1"},
                    {"id": "run-2", "status": "running", "issueId": "issue-2"},
                ]
            if path == "/api/issues/issue-1":
                raise error
            raise AssertionError(path)

    return Stub()


@pytest.mark.parametrize(
    "error",
    [
        drain_guest.DrainError("issue lookup failed"),
        HTTPException("connection dropped"),
        OSError("connection reset"),
        TimeoutError("timed out"),
    ],
)
def test_collect_live_runs_best_effort_tolerates_issue_lookup_failure(error):
    # A failing stale-queued lookup makes run-1 live instead of aborting
    # the sweep, so the later run-2 is still collected.
    live = drain_guest.collect_live_runs(_issue_lookup_api(error), best_effort=True)
    assert [run["id"] for run in live] == ["run-1", "run-2"]


@pytest.mark.parametrize(
    "error",
    [
        drain_guest.DrainError("issue lookup failed"),
        HTTPException("connection dropped"),
        OSError("connection reset"),
        TimeoutError("timed out"),
    ],
)
def test_collect_live_runs_fail_closed_without_best_effort(error):
    with pytest.raises(drain_guest.DrainError):
        drain_guest.collect_live_runs(_issue_lookup_api(error), best_effort=False)


class _StubPaperclip:
    """Scriptable stub: companies_fn / live_runs_fn take a call count."""

    companies_fn = staticmethod(lambda count: [{"id": "company"}])
    live_runs_fn: ClassVar[Callable[[str, int], list[Any]]] = staticmethod(
        lambda endpoint, count: []
    )
    calls: ClassVar[list[tuple[str, str | None]]] = []
    cancel_calls: ClassVar[list[str]] = []
    companies_calls = 0
    live_calls: ClassVar[dict[str, int]] = {}

    def __init__(self, port, deadline):
        del port, deadline

    def call(self, path, body=None, *, method=None):
        type(self).calls.append((path, method))
        if path == "/api/auth/sign-in/email":
            return {}
        if path == "/api/companies":
            type(self).companies_calls += 1
            return type(self).companies_fn(type(self).companies_calls)
        if path.endswith("/live-runs"):
            type(self).live_calls[path] = type(self).live_calls.get(path, 0) + 1
            return type(self).live_runs_fn(path, type(self).live_calls[path])
        if path.endswith("/cancel"):
            type(self).cancel_calls.append(path)
            return {}
        raise AssertionError(path)


def reset_stub(monkeypatch, companies_fn=None, live_runs_fn=None):
    _StubPaperclip.calls = []
    _StubPaperclip.cancel_calls = []
    _StubPaperclip.companies_calls = 0
    _StubPaperclip.live_calls = {}
    _StubPaperclip.companies_fn = staticmethod(
        companies_fn or (lambda _c: [{"id": "company"}])
    )
    _StubPaperclip.live_runs_fn = staticmethod(live_runs_fn or (lambda _ep, _c: []))
    monkeypatch.setattr(drain_guest, "Paperclip", _StubPaperclip)


def test_cancel_retries_after_company_list_failure(
    password_file, fake_clock, monkeypatch, capsys
):
    def companies(count):
        if count == 1:
            raise TimeoutError("companies timed out")
        return [{"id": "company"}]

    def live_runs(_endpoint, count):
        return [{"id": "run-1", "issueId": "issue-1"}] if count == 1 else []

    reset_stub(monkeypatch, companies_fn=companies, live_runs_fn=live_runs)
    drain_guest.cancel_live_runs(12345, password_file, 10)

    assert _StubPaperclip.cancel_calls == ["/api/heartbeat-runs/run-1/cancel"]
    assert "Could not list Paperclip companies" in capsys.readouterr().out


def test_cancel_skips_failing_company_and_cancels_others(
    password_file, fake_clock, monkeypatch, capsys
):
    def companies(_count):
        return [{"id": "a"}, {"id": "b"}]

    def live_runs(endpoint, count):
        if endpoint.endswith("/a/live-runs"):
            return [{"id": "run-a", "issueId": "issue-a"}] if count == 1 else []
        if count == 1:
            raise RuntimeError("company b live-runs failed")
        return []

    reset_stub(monkeypatch, companies_fn=companies, live_runs_fn=live_runs)
    drain_guest.cancel_live_runs(12345, password_file, 10)

    assert _StubPaperclip.cancel_calls == ["/api/heartbeat-runs/run-a/cancel"]
    assert "Could not list live runs for a company" in capsys.readouterr().out


def test_cancel_waits_after_failed_sweep_once_cancels_succeed(
    password_file, fake_clock, monkeypatch, capsys
):
    def live_runs(_endpoint, count):
        if count == 1:
            return [
                {"id": "run-1", "issueId": "issue-1"},
                {"id": "run-2", "issueId": "issue-2"},
            ]
        if count == 2:
            raise TimeoutError("second sweep timed out")
        return []

    reset_stub(monkeypatch, live_runs_fn=live_runs)
    drain_guest.cancel_live_runs(12345, password_file, 10)

    assert _StubPaperclip.cancel_calls == [
        "/api/heartbeat-runs/run-1/cancel",
        "/api/heartbeat-runs/run-2/cancel",
    ]
    out = capsys.readouterr().out
    assert "restoring without cancelling runs" not in out
    assert fake_clock[0] >= 2  # retried after the failed sweep, not returned at once


def test_cancel_action_does_not_resume_leftover_marker(
    password_file, monkeypatch, fake_clock
):
    reset_fake(
        monkeypatch,
        live_runs_fn=lambda count: [{"id": "run-9"}] if count == 1 else [],
    )
    marker = password_file.with_name("quiesced-containers.json")
    marker.write_text('{"start": [["server"]]}')
    monkeypatch.setattr(drain_guest, "DOCKER_BIN", Path(__file__))
    monkeypatch.setattr(drain_guest, "containers", lambda service: ["server"])
    monkeypatch.setattr(drain_guest, "paperclip_port", lambda server: 12345)
    monkeypatch.setattr(
        drain_guest, "docker", Mock(side_effect=AssertionError("docker start"))
    )
    drain_guest.main("cancel", password_file, 60)

    assert FakePaperclip.cancel_calls == ["/api/heartbeat-runs/run-9/cancel"]
    assert marker.is_file()  # left for the snapshot to replace
