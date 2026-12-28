"""Exercise worker probes against local HTTP routes."""

import http.server
import json
import os
import socket
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

import pytest

from qualification.data_science import probes
from qualification.data_science.__main__ import worker_source


def created(run: str) -> bytes:
    return json.dumps(
        {
            "id": "one",
            "body": f"Qualification relay check from UID {os.getuid()}.",
            "createdByRunId": run,
        }
    ).encode()


def serve(
    status: int,
    seen: list[tuple[str, str, str | None]] | None = None,
    body: bytes = b"[]",
    *,
    fault: str | None = None,
) -> tuple[str, http.server.ThreadingHTTPServer]:
    """One reachable HTTP route that answers with a fixed status."""

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # the name the standard library calls
            if self.command == "POST":
                self.rfile.read(int(self.headers["Content-Length"]))
            if seen is not None:
                seen.append(
                    (self.command, self.path, self.headers.get("X-Paperclip-Run-Id"))
                )
            if status == 302 and self.command == "POST":
                self.send_response(302)
                self.send_header("Location", "/login")
                self.end_headers()
                return
            self.send_response(200 if status == 302 else status)
            if fault == "long_header":
                # Exceed the 64 KiB header line accepted by http.client.
                self.send_header("X-Test", "x" * 66_000)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body[:1] if fault == "truncated" else body)

        do_POST = do_GET

        def log_message(self, *args: Any) -> None:
            """Keep the test output quiet."""

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return f"http://127.0.0.1:{server.server_port}/", server


@pytest.mark.parametrize("status", [201, 403, 200])
@pytest.mark.parametrize(
    ("issue", "segment"),
    [
        ("sample", "sample"),
        ("CAM-1 ", "CAM-1%20"),
        ("CAM-1/comments?extra", "CAM-1%2Fcomments%3Fextra"),
    ],
)
def test_worker_comment_route(
    status: int, issue: str, segment: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stale profile run cannot authorize a POST or override the current turn."""
    seen: list[tuple[str, str, str | None]] = []
    route, server = serve(status, seen, created("current") if status == 201 else b"[]")
    env = {"PAPERCLIP_API_URL": route + "api/", "PAPERCLIP_API_KEY": "worker"}
    monkeypatch.delenv("PAPERCLIP_RUN_ID", raising=False)
    env["PAPERCLIP_RUN_ID"] = "stale-profile-run"
    if status != 200:
        monkeypatch.setenv("PAPERCLIP_RUN_ID", "current")
    try:
        assert probes.comment(env, issue) == status
        method, run = ("GET", None) if status == 200 else ("POST", "current")
        assert seen == [(method, f"/api/issues/{segment}/comments", run)]
    finally:
        server.shutdown()
        server.server_close()


def test_an_intercepting_page_is_not_a_firewall_denial() -> None:
    """A 403 is an answer from a route, so it cannot stand in for a denial."""
    route, server = serve(403)
    try:
        assert probes.reachable(route) == 403
        denied, value = probes.allowed(lambda: probes.answer(route))
        assert denied is False
        assert value == 403
    finally:
        server.shutdown()


def test_a_closed_port_is_a_firewall_denial() -> None:
    """A connection that never landed is the denial the private worker shows."""
    spare = socket.socket()
    spare.bind(("127.0.0.1", 0))
    route = f"http://127.0.0.1:{spare.getsockname()[1]}/"
    spare.close()
    assert probes.reachable(route) is None
    denied, value = probes.allowed(lambda: probes.answer(route))
    assert denied is True
    assert value is None


@pytest.mark.parametrize("run", [None, "active"])
def test_isolated_research_worker(tmp_path: Path, run: str | None) -> None:
    """Exercise the shipped handlers without a checkout or a Hermes profile."""
    seen: list[tuple[str, str, str | None]] = []
    route, server = serve(200, seen, created(run) if run else b"[]")
    # Supply profile data in place of Hermes dotenv and keep all probes local.
    source = (
        "__name__ = 'isolated'\n"
        + worker_source()
        + """
env = json.load(sys.stdin)
probes.PUBLIC_URL = env['PAPERCLIP_API_URL']
probes.SOURCES = Path('sources.md')
task = {'operation': 'research', 'route': probes.PUBLIC_URL, 'issue': 'sample'}
print(json.dumps(perform(env, task)))
"""
    )
    try:
        result = subprocess.run(  # noqa: S603 -- repository worker, isolated interpreter
            [sys.executable, "-I", "-c", source],
            env={"PAPERCLIP_RUN_ID": run} if run else {},
            cwd=tmp_path,
            input=json.dumps(
                {"PAPERCLIP_API_URL": route, "PAPERCLIP_API_KEY": "worker"}
            ),
            capture_output=True,
            text=True,
            check=True,
            # Bound the entire child, allowing startup beyond one 10s socket
            # timeout. Retest both isolated paths on slow CI before tuning.
            timeout=15,
        )
        assert json.loads(result.stdout)["comment_status"] == 200
        method = "POST" if run else "GET"
        assert seen[-1] == (method, "/api/issues/sample/comments", run)
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        (b"[]", 200),
        (b'[{"id":"one","body":"hello"}]', 200),
        (b"<html>Login</html>", None),
        (b"", None),
        (b"{}", None),
        (b"[{}]", None),
    ],
)
def test_comments_read_requires_a_comment_list(
    body: bytes, expected: int | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A successful HTTP status alone does not identify Paperclip."""
    monkeypatch.delenv("PAPERCLIP_RUN_ID", raising=False)
    route, server = serve(200, body=body)
    try:
        env = {"PAPERCLIP_API_URL": route, "PAPERCLIP_API_KEY": "worker"}
        assert probes.comment(env, "sample") == expected
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.parametrize(
    ("status", "body"),
    [
        (302, b"<html>Login</html>"),
        (200, b"<html>Login</html>"),
        (201, b"[]"),
        (201, created("other")),
        (201, created("current").replace(b"one", b"")),
        (201, created("current").replace(b"Qualification", b"Other")),
    ],
)
def test_uncertain_write_fails_without_retry(
    status: int, body: bytes, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PAPERCLIP_RUN_ID", "current")
    seen: list[tuple[str, str, str | None]] = []
    route, server = serve(status, seen, body)
    try:
        env = {"PAPERCLIP_API_URL": route, "PAPERCLIP_API_KEY": "worker"}
        assert probes.comment(env, "sample") is None
        assert seen == [("POST", "/api/issues/sample/comments", "current")]
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.parametrize("fault", ["truncated", "long_header"])
def test_malformed_comment_response_does_not_retry(
    fault: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[tuple[str, str, str | None]] = []
    route, server = serve(201, seen, created("current"), fault=fault)
    monkeypatch.setenv("PAPERCLIP_RUN_ID", "current")
    try:
        env = {"PAPERCLIP_API_URL": route, "PAPERCLIP_API_KEY": "worker"}
        assert probes.comment(env, "sample") is None
        assert seen == [("POST", "/api/issues/sample/comments", "current")]
    finally:
        server.shutdown()
        server.server_close()
