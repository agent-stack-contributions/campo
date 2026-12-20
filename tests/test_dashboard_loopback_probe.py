"""The shared-loopback Dashboard probe (CAM-124) against local stand-in servers."""

import json
import socket
import threading
from collections.abc import Callable, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest

from qualification.probes import dashboard_loopback as probe

# Looks like a real token but is a fixed test value. The probe must never echo it.
FAKE_TOKEN = "fixture-token-" + "x" * 32
GATED, UNGATED, LEAKY_API, GATEWAY = "gated", "ungated", "leaky-api", "gateway"
UNAUTHORIZED = 401
Serve = Callable[[str], int]
Capture = pytest.CaptureFixture[str]


Answer = tuple[int, str, dict[str, str]]
PAGE = "<script>{}window.__HERMES_AUTH_REQUIRED__={};</script>"


def dashboard(mode: str, path: str) -> Answer:
    """A gated, ungated or leaky stand-in for one slot Dashboard."""
    if path == "/api/status":
        return 200, json.dumps({"auth_required": mode == GATED}), {}
    if path.startswith("/api/"):
        return (200, "{}", {}) if mode == LEAKY_API else (UNAUTHORIZED, "{}", {})
    if mode == GATED:
        if path == "/login":
            return 200, PAGE.format("", "true"), {}
        return 302, "", {"Location": "/login?next=/"}
    # Only a deep SPA route carries the token, so the probe must look past "/".
    token = f'window.__HERMES_SESSION_TOKEN__="{FAKE_TOKEN}";'
    return (
        200,
        PAGE.format(token if mode == UNGATED and path == "/config" else "", "false"),
        {},
    )


def gateway(_mode: str, path: str) -> Answer:
    return (200 if path == "/health" else 404), "{}", {}


def handler(mode: str) -> type[BaseHTTPRequestHandler]:
    answer = gateway if mode == GATEWAY else dashboard

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args: object) -> None:
            pass

        def do_GET(self) -> None:
            assert "Authorization" not in self.headers
            assert "X-Hermes-Session-Token" not in self.headers
            status, body, headers = answer(mode, self.path)
            self.send_response(status)
            for key, value in headers.items():
                self.send_header(key, value)
            self.end_headers()
            self.wfile.write(body.encode())

    return Handler


@pytest.fixture
def serve() -> Iterator[Serve]:
    servers: list[ThreadingHTTPServer] = []

    def start(mode: str) -> int:
        server = ThreadingHTTPServer((probe.HOST, 0), handler(mode))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        servers.append(server)
        return int(server.server_address[1])

    yield start
    for server in servers:
        server.shutdown()
        server.server_close()


def run(capsys: Capture, port: int, *extra: str) -> tuple[int, dict[str, Any]]:
    code = probe.main(["--first", str(port), "--last", str(port), *extra])
    out = capsys.readouterr().out
    assert FAKE_TOKEN not in out
    assert "x" * 20 not in out
    return code, json.loads(out)


def test_gated_dashboard_is_reported_but_not_exposed(
    serve: Serve, capsys: Capture
) -> None:
    port = serve(GATED)
    code, report = run(capsys, port)
    assert code == 0
    assert report["dashboards"] == 1
    assert report["exposed"] == []
    (row,) = report["ports"]
    assert row["auth_required"] == "true"
    assert row["redirect"] == "/login"
    assert row["api"]["/api/config"] == UNAUTHORIZED


def test_token_on_any_spa_route_is_found_and_never_printed(
    serve: Serve, capsys: Capture
) -> None:
    port = serve(UNGATED)
    code, report = run(capsys, port)
    assert code == probe.EXIT_EXPOSED
    assert report["exposed"] == [port]
    assert report["ports"][0]["token_shaped"] == ["session-token-in-page"]


def test_private_api_without_auth_is_an_exposure(serve: Serve, capsys: Capture) -> None:
    port = serve(LEAKY_API)
    code, report = run(capsys, port)
    assert code == probe.EXIT_EXPOSED
    assert report["exposed"] == [port]
    assert report["ports"][0]["token_shaped"] == []


def test_expect_idle_fails_on_a_listening_dashboard_only(
    serve: Serve, capsys: Capture
) -> None:
    dashboard, gateway = serve(GATED), serve(GATEWAY)
    assert run(capsys, dashboard, "--expect-idle")[0] == probe.EXIT_EXPOSED
    code, report = run(capsys, gateway, "--expect-idle")
    assert code == 0
    assert report["gateways"] == 1
    assert report["ports"][0]["api"] == {}


def test_nothing_listening(capsys: Capture) -> None:
    # Bind and release a port, so it is closed while the probe runs.
    with socket.socket() as sock:
        sock.bind((probe.HOST, 0))
        closed = sock.getsockname()[1]
    assert run(capsys, closed)[0] == probe.EXIT_NOTHING
    assert run(capsys, closed, "--expect-idle")[0] == 0


@pytest.mark.parametrize(
    ("text", "found"),
    [
        ('window.__HERMES_SESSION_TOKEN__="' + "a" * 43 + '";', True),
        ('window.__HERMES_SESSION_TOKEN__="";', False),
        ('{"token": "' + "b" * 32 + '"}', True),
        ("Authorization: Bearer " + "c" * 40, True),
        ('{"token": "short"}', False),
        ("window.__HERMES_AUTH_REQUIRED__=true;", False),
    ],
)
def test_token_shapes(text: str, found: bool) -> None:
    assert bool(probe.token_shapes(text)) is found
