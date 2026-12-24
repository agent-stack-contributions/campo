"""Exercise the shared report and its two sandbox commands."""

import json
import os
import subprocess
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from unittest.mock import Mock

import pytest

from control_plane.sandbox import cli, recovery


@pytest.fixture
def paperclip():
    seen: list[tuple[str, str]] = []
    replies: dict[str, object] = {"/api/companies": []}

    class Handler(BaseHTTPRequestHandler):
        def respond(self, payload):
            self.end_headers()
            self.wfile.write(json.dumps(payload).encode())

        def do_POST(self):
            seen.append(("POST", self.path))
            assert self.path == "/api/auth/sign-in/email"
            assert json.loads(self.rfile.read(int(self.headers["Content-Length"]))) == {
                "email": "owner@example.test",
                "password": "fake-password",
            }
            self.send_response(200)
            self.send_header("Set-Cookie", "session=fixture; Path=/; HttpOnly")
            self.respond({})

        def do_GET(self):
            seen.append(("GET", self.path))
            assert self.headers["Cookie"] == "session=fixture"
            self.send_response(200 if self.path in replies else 503)
            self.respond(replies.get(self.path))

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever)
        thread.start()
        try:
            yield server.server_port, seen, replies
        finally:
            server.shutdown()
            thread.join()


def test_reports_only_current_holds_across_companies(paperclip, tmp_path, capsys):
    port, seen, replies = paperclip
    password = tmp_path / "password"
    password.write_text("fake-password")
    action = {
        "cause": recovery.CAUSE,
        "status": "active",
        "evidence": {"runId": "run-lost", "runError": "private error text"},
    }
    replies.update(
        {
            "/api/companies": [{"id": "first", "issuePrefix": "ONE"}, {"id": "second"}],
            "/api/companies/first/issues?limit=100": [
                {"id": "a", "identifier": "ONE-1"},
                {
                    "id": "b",
                    "identifier": "ONE-2",
                    "activeRecoveryAction": None,
                    "executionBlocker": None,
                },
                {
                    "id": "c",
                    "identifier": "ONE-3",
                    "activeRecoveryAction": {**action, "cause": "other"},
                    "executionBlocker": None,
                },
                {"id": "d", "identifier": "ONE-4", "executionBlocker": None},
            ],
            "/api/companies/second/issues?limit=100": [
                {
                    "id": "e",
                    "identifier": "TWO-1",
                    "activeRecoveryAction": {
                        **action,
                        "status": "escalated",
                        "evidence": {},
                    },
                },
                {"id": "f", "activeRecoveryAction": {**action, "evidence": {}}},
            ],
            "/api/issues/a/recovery-actions": {"active": action, "actions": [action]},
            "/api/issues/b": {"status": "in_progress", "executionBlocker": None},
            "/api/issues/c": {"status": "in_progress", "executionBlocker": None},
            "/api/issues/d/recovery-actions": {
                "active": None,
                "actions": [{**action, "status": "resolved"}],
            },
            "/api/issues/d": {"status": "in_progress", "executionBlocker": None},
            "/api/issues/e": {
                "executionBlocker": {"cause": recovery.CAUSE, "runId": "run-stopped"}
            },
            "/api/issues/f": {"executionBlocker": None},
        }
    )
    recovery.report(port, "https://board.example.test", "owner@example.test", password)
    assert capsys.readouterr().out.splitlines() == [
        "Work waiting for your decision:",
        "  ONE-1 | run run-lost | https://board.example.test/ONE/issues/ONE-1",
        "  TWO-1 | run run-stopped | https://board.example.test/TWO/issues/TWO-1",
        "  f | run not recorded | https://board.example.test/issues/f",
    ]
    assert seen == [
        ("POST", "/api/auth/sign-in/email"),
        ("GET", "/api/companies"),
        ("GET", "/api/companies/first/issues?limit=100"),
        ("GET", "/api/issues/a/recovery-actions"),
        ("GET", "/api/issues/b"),
        ("GET", "/api/issues/c"),
        ("GET", "/api/issues/d/recovery-actions"),
        ("GET", "/api/issues/d"),
        ("GET", "/api/companies/second/issues?limit=100"),
        ("GET", "/api/issues/e"),
        ("GET", "/api/issues/f"),
    ]


def test_reports_hold_on_a_later_issue_page(paperclip, tmp_path, capsys, monkeypatch):
    from control_plane.delivery import board

    monkeypatch.setattr(board, "LIMIT", 2)
    port, seen, replies = paperclip
    password = tmp_path / "password"
    password.write_text("fake-password")
    action = {
        "cause": recovery.CAUSE,
        "status": "active",
        "evidence": {"runId": "run-later"},
    }
    replies.update(
        {
            "/api/companies": [{"id": "first", "issuePrefix": "ONE"}],
            "/api/companies/first/issues?limit=2": [
                {
                    "id": "a",
                    "identifier": "ONE-1",
                    "activeRecoveryAction": None,
                    "executionBlocker": None,
                },
                {
                    "id": "b",
                    "identifier": "ONE-2",
                    "activeRecoveryAction": None,
                    "executionBlocker": None,
                },
            ],
            "/api/companies/first/issues?limit=2&offset=2": [
                {"id": "c", "identifier": "ONE-3", "activeRecoveryAction": action},
            ],
            "/api/issues/a": {"status": "in_progress", "executionBlocker": None},
            "/api/issues/b": {"status": "in_progress", "executionBlocker": None},
        }
    )
    recovery.report(port, "https://board.example.test", "owner@example.test", password)
    assert capsys.readouterr().out.splitlines() == [
        "Work waiting for your decision:",
        "  ONE-3 | run run-later | https://board.example.test/ONE/issues/ONE-3",
    ]
    assert [
        path for _, path in seen if path.startswith("/api/companies/first/issues")
    ] == [
        "/api/companies/first/issues?limit=2",
        "/api/companies/first/issues?limit=2&offset=2",
    ]


def test_reports_execution_blocker_without_recovery_action(paperclip, tmp_path, capsys):
    port, seen, replies = paperclip
    password = tmp_path / "password"
    password.write_text("fake-password")
    replies.update(
        {
            "/api/companies": [{"id": "first", "issuePrefix": "ONE"}],
            "/api/companies/first/issues?limit=100": [
                # Held, no recovery action, and the list omits the field:
                # read the task on its own.
                {
                    "id": "h",
                    "identifier": "ONE-9",
                    "status": "blocked",
                    "assigneeAgentId": "agent-held",
                    "activeRecoveryAction": None,
                },
                # Held, but the list already carries the blocker.
                {
                    "id": "v",
                    "identifier": "ONE-10",
                    "status": "in_progress",
                    "assigneeAgentId": "agent-listed",
                    "activeRecoveryAction": None,
                    "executionBlocker": {"kind": "decision"},
                },
                # No hold.
                {
                    "id": "u",
                    "identifier": "ONE-11",
                    "status": "in_progress",
                    "assigneeAgentId": "agent-ok",
                    "activeRecoveryAction": None,
                },
                # Closed tasks are not open, even with a blocker.
                {
                    "id": "x",
                    "identifier": "ONE-12",
                    "status": "done",
                    "assigneeAgentId": "agent-done",
                    "activeRecoveryAction": None,
                    "executionBlocker": {"cause": recovery.CAUSE},
                },
            ],
            "/api/issues/h": {
                "executionBlocker": {"cause": recovery.CAUSE, "runId": "run-held"}
            },
            "/api/issues/u": {"executionBlocker": None},
        }
    )
    recovery.report(port, "https://board.example.test", "owner@example.test", password)
    assert capsys.readouterr().out.splitlines() == [
        "Work waiting for your decision:",
        "  ONE-9 | assignee agent-held | legacy_execution_requires_reconciliation | run run-held | https://board.example.test/ONE/issues/ONE-9",
        "  ONE-10 | assignee agent-listed | decision | https://board.example.test/ONE/issues/ONE-10",
    ]
    # The unheld task must be fetched (field absent) but not listed; the
    # list-carried blocker must not trigger a single read.
    assert ("/api/issues/h") in [path for _, path in seen]
    assert ("/api/issues/u") in [path for _, path in seen]
    assert "/api/issues/v" not in [path for _, path in seen]
    assert "/api/issues/x" not in [path for _, path in seen]


def test_reports_no_execution_blocker_when_detail_is_terminal(
    paperclip, tmp_path, capsys
):
    # Regression: the list omits both status and executionBlocker, and the
    # single-issue detail shows a terminal task with a blocker. It must
    # not be listed.
    port, seen, replies = paperclip
    password = tmp_path / "password"
    password.write_text("fake-password")
    replies.update(
        {
            "/api/companies": [{"id": "first", "issuePrefix": "ONE"}],
            "/api/companies/first/issues?limit=100": [
                {
                    "id": "closed",
                    "identifier": "ONE-1",
                    "activeRecoveryAction": None,
                },
                {
                    "id": "cancelled",
                    "identifier": "ONE-2",
                    "activeRecoveryAction": None,
                },
            ],
            "/api/issues/closed": {
                "status": "done",
                "executionBlocker": {"cause": recovery.CAUSE},
            },
            "/api/issues/cancelled": {
                "status": "cancelled",
                "executionBlocker": {"cause": recovery.CAUSE},
            },
        }
    )
    recovery.report(port, "https://board.example.test", "owner@example.test", password)
    assert capsys.readouterr().out.splitlines() == [
        "Work waiting for your decision:",
        "  No interrupted work needs a decision.",
    ]
    paths = [path for _, path in seen]
    assert "/api/issues/closed" in paths
    assert "/api/issues/cancelled" in paths


def test_reports_no_execution_blocker_when_list_omits_status_but_detail_is_terminal(
    paperclip, tmp_path, capsys
):
    # Regression for reviews 656/657: the list omits status but carries
    # executionBlocker. The fetched detail must still be validated, so
    # done/cancelled tasks are not listed; an open detail still is.
    port, seen, replies = paperclip
    password = tmp_path / "password"
    password.write_text("fake-password")
    blocker = {"cause": recovery.CAUSE}
    replies.update(
        {
            "/api/companies": [{"id": "first", "issuePrefix": "ONE"}],
            "/api/companies/first/issues?limit=100": [
                {
                    "id": "closed",
                    "identifier": "ONE-1",
                    "activeRecoveryAction": None,
                    "executionBlocker": blocker,
                },
                {
                    "id": "cancelled",
                    "identifier": "ONE-2",
                    "activeRecoveryAction": None,
                    "executionBlocker": blocker,
                },
                {
                    "id": "open",
                    "identifier": "ONE-3",
                    "activeRecoveryAction": None,
                    "executionBlocker": blocker,
                },
            ],
            "/api/issues/closed": {"status": "done", "executionBlocker": blocker},
            "/api/issues/cancelled": {
                "status": "cancelled",
                "executionBlocker": blocker,
            },
            "/api/issues/open": {"status": "in_progress", "executionBlocker": blocker},
        }
    )
    recovery.report(port, "https://board.example.test", "owner@example.test", password)
    assert capsys.readouterr().out.splitlines() == [
        "Work waiting for your decision:",
        "  ONE-3 | assignee unassigned | legacy_execution_requires_reconciliation | https://board.example.test/ONE/issues/ONE-3",
    ]
    paths = [path for _, path in seen]
    assert "/api/issues/closed" in paths
    assert "/api/issues/cancelled" in paths
    assert "/api/issues/open" in paths


def test_reports_detail_only_blocker_when_list_blocker_is_null(
    paperclip, tmp_path, capsys
):
    # Regression for review 660: the list carries status but serializes
    # executionBlocker as null, while the detail holds a blocker. The
    # detail must be fetched (after the recovery-actions fallback) and
    # the hold listed; a null detail blocker is not listed.
    port, seen, replies = paperclip
    password = tmp_path / "password"
    password.write_text("fake-password")
    replies.update(
        {
            "/api/companies": [{"id": "first", "issuePrefix": "ONE"}],
            "/api/companies/first/issues?limit=100": [
                {
                    "id": "h",
                    "identifier": "ONE-1",
                    "status": "in_progress",
                    "executionBlocker": None,
                },
                {
                    "id": "n",
                    "identifier": "ONE-2",
                    "status": "in_progress",
                    "executionBlocker": None,
                },
                # Same null blocker, but the list also omits status
                # (review 661): open detail is listed, terminal is not.
                {
                    "id": "s",
                    "identifier": "ONE-3",
                    "activeRecoveryAction": None,
                    "executionBlocker": None,
                },
                {
                    "id": "term",
                    "identifier": "ONE-4",
                    "activeRecoveryAction": None,
                    "executionBlocker": None,
                },
            ],
            "/api/issues/h/recovery-actions": {"active": None, "actions": []},
            "/api/issues/n/recovery-actions": {"active": None, "actions": []},
            "/api/issues/h": {
                "status": "in_progress",
                "executionBlocker": {
                    "cause": recovery.CAUSE,
                    "runId": "run-held",
                },
            },
            "/api/issues/n": {"status": "in_progress", "executionBlocker": None},
            "/api/issues/s": {
                "status": "in_progress",
                "executionBlocker": {"cause": recovery.CAUSE},
            },
            "/api/issues/term": {
                "status": "done",
                "executionBlocker": {"cause": recovery.CAUSE},
            },
        }
    )
    recovery.report(port, "https://board.example.test", "owner@example.test", password)
    assert capsys.readouterr().out.splitlines() == [
        "Work waiting for your decision:",
        "  ONE-1 | assignee unassigned | legacy_execution_requires_reconciliation | run run-held | https://board.example.test/ONE/issues/ONE-1",
        "  ONE-3 | assignee unassigned | legacy_execution_requires_reconciliation | https://board.example.test/ONE/issues/ONE-3",
    ]
    paths = [path for _, path in seen]
    assert "/api/issues/h/recovery-actions" in paths
    assert "/api/issues/h" in paths
    assert "/api/issues/n" in paths
    assert "/api/issues/s" in paths
    assert "/api/issues/term" in paths


def test_empty_and_unavailable_reports_differ(paperclip, tmp_path, capsys):
    port, _, replies = paperclip
    password = tmp_path / "password"
    password.write_text("fake-password")
    recovery.report(port, "https://board.example.test", "owner@example.test", password)
    assert "No interrupted work needs a decision." in capsys.readouterr().out
    del replies["/api/companies"]
    with pytest.raises(RuntimeError, match="HTTP 503"):
        recovery.report(
            port, "https://board.example.test", "owner@example.test", password
        )
    assert "No interrupted work" not in capsys.readouterr().out


def test_guest_entrypoint_reports_failure_without_claiming_no_holds(
    paperclip, tmp_path
):
    port, _, replies = paperclip
    del replies["/api/companies"]
    private = tmp_path / "private"
    private.mkdir()
    (private / "paperclip-password").write_text("fake-password")
    run = subprocess.run(  # noqa: S603 -- run only the Campo helper under test
        [
            sys.executable,
            "-m",
            "control_plane.sandbox.recovery",
            str(port),
            "http://127.0.0.1",
        ],
        env={**os.environ, "CAMPO_GUEST_HOME": str(tmp_path)},
        capture_output=True,
        text=True,
        check=False,
    )
    assert run.returncode == 1
    assert run.stdout == "Work waiting for your decision:\n"
    assert run.stderr == "Could not read the interrupted work from Paperclip.\n"


@pytest.fixture
def sandbox(tmp_path, monkeypatch):
    lab = cli.Sandbox("limactl", tmp_path, "campo-work")
    lab.state.touch()
    config = {
        "revision": "abc",
        "ports": {"paperclip": 3100, "zulip": 3101, "forgejo": 3102},
    }
    monkeypatch.setattr(lab, "instance_status", lambda: "Running")
    monkeypatch.setattr(lab, "source", lambda config: "/staged")
    monkeypatch.setattr(lab, "read", lambda: config)
    return lab, config


@pytest.mark.parametrize("command", ["status", "doctor"])
@pytest.mark.parametrize("published", [False, True])
def test_both_commands_call_guest_report(sandbox, monkeypatch, command, published):
    lab, config = sandbox
    guest = Mock(return_value=b"")
    monkeypatch.setattr(lab, "guest", guest)
    board = "http://127.0.0.1:3100"
    if published:
        config["access"] = {"domain": "example.test", "port": 8443}
        board = "https://paperclip-work.example.test:8443"
    getattr(lab, command)()
    operations = [call.args[7:] for call in guest.call_args_list]
    assert ("check", "recovery") in operations
    assert ("recovery", "3100", board) in operations
    normal = ("install", "--status") if command == "status" else ("doctor",)
    assert normal in operations


@pytest.mark.parametrize("old_guest", [False, True])
def test_status_keeps_working_when_report_is_unavailable(
    sandbox, monkeypatch, capsys, old_guest
):
    lab, _ = sandbox

    def guest(*args, **_kwargs):
        if old_guest and args[7:] == ("check", "recovery"):
            raise subprocess.CalledProcessError(1, args)
        if args[7] == "recovery":
            raise subprocess.TimeoutExpired(args, 20)
        return b""

    monkeypatch.setattr(lab, "guest", guest)
    lab.status()
    out = capsys.readouterr().out
    assert "Last applied revision: abc" in out
    assert ("upgrade the sandbox" if old_guest else "unavailable or incomplete") in out


def test_stopped_status_does_not_call_guest(sandbox, monkeypatch):
    lab, _ = sandbox
    monkeypatch.setattr(lab, "instance_status", lambda: "Stopped")
    guest = Mock()
    monkeypatch.setattr(lab, "guest", guest)
    lab.status()
    guest.assert_not_called()
