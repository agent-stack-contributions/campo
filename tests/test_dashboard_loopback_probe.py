"""The shared-loopback Dashboard probe (CAM-124) against local stand-in servers."""

import json
import socket
import threading
import time
from collections.abc import Callable, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest

from qualification.probes import dashboard_loopback as probe

# Looks like a real token but is a fixed test value. The probe must never echo it.
FAKE_TOKEN = "fixture-token-" + "x" * 32
GATED, UNGATED, LEAKY_API, GATEWAY = "gated", "ungated", "leaky-api", "gateway"
# Hard to classify from "/": "/" is slower than the timeout, or the Dashboard is
# headless (HERMES_SERVE_HEADLESS) or unbuilt and answers 404 JSON on every page.
SLOW_ROOT, HEADLESS, BIG_PAGE = "slow-root", "headless", "big-page"
# Gated, but the token leaks in a response header or on the /login page.
HEADER_LEAK, LOGIN_LEAK = "header-leak", "login-leak"
# Gated, but the /login redirect carries the token in its query string, or "/"
# hands an unauthenticated caller a session cookie.
QUERY_LEAK, COOKIE_LEAK = "query-leak", "cookie-leak"
# Gated, but /login leaks the token in a header that only its name gives away, or in
# the first of two headers with the same name.
NAMED_LEAK, REPEATED_LEAK = "named-leak", "repeated-leak"
LOGIN_HEADERS: dict[str, dict[str, str | list[str]]] = {
    NAMED_LEAK: {"X-Hermes-Session-Token": FAKE_TOKEN},
    REPEATED_LEAK: {"X-Debug": [f"token={FAKE_TOKEN}", "ok"]},
}
# Listens but answers like neither a gateway nor a Dashboard.
STRANGER = "stranger"
# Short limits keep the failure tests fast. They scale with each other, not with
# the real values.
TEST_TIMEOUT_S, TEST_MAX_BODY = 0.3, 4096
UNAUTHORIZED = 401
Serve = Callable[[str], int]
Capture = pytest.CaptureFixture[str]


Answer = tuple[int, str, dict[str, str | list[str]]]
PAGE = "<script>{}window.__HERMES_AUTH_REQUIRED__={};</script>"
TOKEN_JS = f'window.__HERMES_SESSION_TOKEN__="{FAKE_TOKEN}";'


def dashboard(mode: str, path: str) -> Answer:
    """A stand-in for one slot Dashboard in the given mode."""
    if mode == "fragment" and path == "/":
        return 302, "", {"Location": f"/login#token={FAKE_TOKEN}"}
    if mode in ("short", "short-leak") and path == "/login":
        body = "hello" if mode == "short" else f"token={FAKE_TOKEN}"
        return 200, body, {"Content-Length": "80"}
    if mode == SLOW_ROOT and path == "/":
        time.sleep(TEST_TIMEOUT_S * 2)
    if mode == STRANGER:
        return (200 if path == "/" else 404), "<html>something else</html>", {}
    if mode == HEADLESS and not path.startswith("/api/"):
        return 404, json.dumps({"detail": "Not Found"}), {}
    if mode == BIG_PAGE:
        # The marker is early, as on a real page; the token sits past MAX_BODY.
        big = PAGE.format("", "false") + " " * TEST_MAX_BODY + PAGE.format(TOKEN_JS, "")
        if path.startswith("/api/") or path == "/health":
            return UNAUTHORIZED, "{}", {}
        return 200, big, {}
    if path == "/api/status":
        return 200, json.dumps({"auth_required": mode != UNGATED}), {}
    if path.startswith("/api/"):
        return (200, "{}", {}) if mode == LEAKY_API else (UNAUTHORIZED, "{}", {})
    return page(GATED if mode in ("fragment", "short", "short-leak") else mode, path)


def page(mode: str, path: str) -> Answer:
    """A page (not an API) from a gated or ungated stand-in Dashboard."""
    leaks = (HEADER_LEAK, LOGIN_LEAK, QUERY_LEAK, COOKIE_LEAK, *LOGIN_HEADERS)
    if mode in (GATED, SLOW_ROOT, *leaks):
        if path == "/login":
            script = TOKEN_JS if mode == LOGIN_LEAK else ""
            return 200, PAGE.format(script, "true"), LOGIN_HEADERS.get(mode, {})
        headers: dict[str, str | list[str]] = {"Location": "/login?next=/"}
        if mode == QUERY_LEAK:
            headers["Location"] = f"/login?token={FAKE_TOKEN}"
        if mode == COOKIE_LEAK:
            headers["Set-Cookie"] = f"hermes_session={FAKE_TOKEN}; HttpOnly"
        if mode == HEADER_LEAK:
            headers["X-Debug-Auth"] = f"Bearer {FAKE_TOKEN}"
        return 302, "", headers
    # Only a deep SPA route carries the token, so the probe must look past "/".
    return (
        200,
        PAGE.format(TOKEN_JS if mode == UNGATED and path == "/config" else "", "false"),
        {},
    )


def gateway(_mode: str, path: str) -> Answer:
    return (200 if path == "/health" else 404), "{}", {}


def handler(mode: str, targets: list[str]) -> type[BaseHTTPRequestHandler]:
    answer = gateway if mode == GATEWAY else dashboard

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args: object) -> None:
            pass

        def do_GET(self) -> None:
            assert "Authorization" not in self.headers
            assert "X-Hermes-Session-Token" not in self.headers
            targets.append(self.path)
            status, body, headers = answer(mode, self.path)
            self.send_response(status)
            for key, value in headers.items():
                # A list is sent as one header line per item.
                for item in [value] if isinstance(value, str) else value:
                    self.send_header(key, item)
            self.end_headers()
            self.wfile.write(body.encode())

    return Handler


@pytest.fixture(autouse=True)
def short_limits(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(probe, "TIMEOUT_S", TEST_TIMEOUT_S)
    monkeypatch.setattr(probe, "MAX_BODY", TEST_MAX_BODY)


@pytest.fixture
def targets() -> list[str]:
    return []


@pytest.fixture
def serve(targets: list[str]) -> Iterator[Serve]:
    servers: list[ThreadingHTTPServer] = []

    def start(mode: str) -> int:
        server = ThreadingHTTPServer((probe.HOST, 0), handler(mode, targets))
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
    # A gateway has no /api/status, and its other APIs are not asked.
    assert report["ports"][0]["api"] == {"/api/status": 404}


def test_nothing_listening(capsys: Capture) -> None:
    # Bind and release a port, so it is closed while the probe runs.
    with socket.socket() as sock:
        sock.bind((probe.HOST, 0))
        closed = sock.getsockname()[1]
    assert run(capsys, closed)[0] == probe.EXIT_NOTHING
    # An idle sandbox still has slot gateways, so an empty range under --expect-idle
    # means the probe can't see the slot loopback. It must not pass.
    assert run(capsys, closed, "--expect-idle")[0] == probe.EXIT_NOTHING


@pytest.mark.parametrize(
    ("first", "last"), [("18699", "18642"), ("0", "0"), ("70000", "70001")]
)
def test_empty_or_invalid_range_is_rejected(first: str, last: str) -> None:
    with pytest.raises(SystemExit) as exit_info:
        probe.main(["--first", first, "--last", last, "--expect-idle"])
    assert exit_info.value.code == 2  # argparse usage error


@pytest.mark.parametrize(
    ("text", "found"),
    [
        ('window.__HERMES_SESSION_TOKEN__="' + "a" * 43 + '";', True),
        ('window.__HERMES_SESSION_TOKEN__="";', False),
        ('{"token": "' + "b" * 32 + '"}', True),
        ("Authorization: Bearer " + "c" * 40, True),
        ("Location: /login?token=" + "d" * 43, True),
        ("token=" + "e" * 43, True),
        ("token=short&next=/", False),
        ('{"token": "short"}', False),
        ("window.__HERMES_AUTH_REQUIRED__=true;", False),
    ],
)
def test_token_shapes(text: str, found: bool) -> None:
    assert bool(probe.token_shapes(text)) is found


@pytest.mark.parametrize("mode", [HEADLESS, SLOW_ROOT])
def test_dashboard_found_by_api_status_when_root_does_not_show_it(
    serve: Serve, capsys: Capture, mode: str
) -> None:
    # The review's reproductions: a headless or unbuilt Dashboard answers 404 JSON on
    # "/", and a slow one times out there. Both must still fail --expect-idle.
    port = serve(mode)
    code, report = run(capsys, port, "--expect-idle")
    assert code == probe.EXIT_EXPOSED
    assert report["dashboards"] == 1
    (row,) = report["ports"]
    assert row["kind"] == "dashboard"
    assert row["api"]["/api/status"] == 200
    assert row["api"]["/api/config"] == UNAUTHORIZED
    # Without --expect-idle the headless one passes; the slow one could not be read
    # in full, so it is inconclusive, not a pass.
    code, report = run(capsys, port)
    if mode == HEADLESS:
        assert code == 0
        assert report["inconclusive"] == []
    else:
        assert code == probe.EXIT_INCONCLUSIVE
        assert report["ports"][0]["failed"] == {"/": "TimeoutError"}


@pytest.mark.parametrize("extra", [(), ("--expect-idle",)])
def test_unclassified_listener_is_inconclusive_not_a_pass(
    serve: Serve, capsys: Capture, extra: tuple[str, ...]
) -> None:
    port = serve(STRANGER)
    code, report = run(capsys, port, *extra)
    assert code == probe.EXIT_INCONCLUSIVE
    assert report["inconclusive"] == [port]
    assert report["dashboards"] == report["gateways"] == 0
    (row,) = report["ports"]
    assert row["kind"] == "unknown"
    # An unknown port still gets the full Dashboard checks, in case it is one.
    assert set(row["api"]) == {"/api/status", *probe.PRIVATE}


@pytest.mark.parametrize(
    ("mode", "shape"),
    [
        (HEADER_LEAK, "bearer-value"),
        (LOGIN_LEAK, "session-token-in-page"),
        (QUERY_LEAK, "token-field"),
        (COOKIE_LEAK, "set-cookie"),
        (NAMED_LEAK, "token-field"),
        (REPEATED_LEAK, "token-field"),
    ],
)
def test_token_in_header_or_on_redirect_target_is_found(
    serve: Serve, capsys: Capture, mode: str, shape: str
) -> None:
    port = serve(mode)
    code, report = run(capsys, port)
    assert code == probe.EXIT_EXPOSED
    (row,) = report["ports"]
    assert row["redirect"] == "/login"
    assert row["token_shaped"] == [shape]


@pytest.fixture
def mute() -> Iterator[int]:
    """A port that accepts and then drops every connection without answering."""
    listener = socket.create_server((probe.HOST, 0))
    stop = threading.Event()

    def drop() -> None:
        while not stop.is_set():
            try:
                connection, _ = listener.accept()
            except OSError:
                return
            connection.close()

    thread = threading.Thread(target=drop, daemon=True)
    thread.start()
    yield int(listener.getsockname()[1])
    stop.set()
    listener.close()


@pytest.fixture
def hung_beside_gateway(serve: Serve) -> Iterator[int]:
    """A gateway port whose next port listens with a full accept queue."""
    for _ in range(50):
        port = serve(GATEWAY)
        try:
            listener = socket.create_server((probe.HOST, port + 1), backlog=0)
        except OSError:
            continue  # The next port is taken; try another pair.
        break
    else:
        pytest.fail("no two adjacent free ports")
    clients: list[socket.socket] = []
    try:
        # Never accept, and connect until the kernel stops completing handshakes.
        for _ in range(16):
            client = socket.socket()
            clients.append(client)
            client.settimeout(TEST_TIMEOUT_S)
            try:
                client.connect((probe.HOST, port + 1))
            except TimeoutError:
                break
        else:
            pytest.fail("the accept queue never filled")
        yield port
    finally:
        for client in clients:
            client.close()
        listener.close()


@pytest.mark.parametrize("extra", [(), ("--expect-idle",)])
def test_hung_listener_beside_a_gateway_is_inconclusive(
    hung_beside_gateway: int, capsys: Capture, extra: tuple[str, ...]
) -> None:
    first, hung = hung_beside_gateway, hung_beside_gateway + 1
    code = probe.main(["--first", str(first), "--last", str(hung), *extra])
    report = json.loads(capsys.readouterr().out)
    assert code == probe.EXIT_INCONCLUSIVE
    assert report["listening"] == 2
    assert report["gateways"] == 1
    assert report["inconclusive"] == [hung]
    assert report["ports"][1]["failed"]["/"] == "TimeoutError"


@pytest.mark.parametrize("extra", [(), ("--expect-idle",)])
def test_port_where_every_request_fails_is_inconclusive(
    mute: int, capsys: Capture, extra: tuple[str, ...]
) -> None:
    code, report = run(capsys, mute, *extra)
    assert code == probe.EXIT_INCONCLUSIVE
    (row,) = report["ports"]
    assert row["kind"] == "unknown"
    assert set(row["failed"]) >= {"/", "/health", *probe.PRIVATE}


def test_body_past_max_body_is_reported_not_passed(
    serve: Serve, capsys: Capture
) -> None:
    port = serve(BIG_PAGE)
    code, report = run(capsys, port)
    assert code == probe.EXIT_INCONCLUSIVE
    (row,) = report["ports"]
    assert row["kind"] == "dashboard"
    assert row["token_shaped"] == []
    assert "/" in row["truncated"]


def test_header_match_does_not_span_two_headers() -> None:
    # An empty token header followed by a long header name is not a token.
    headers = [("x-token", ""), ("strict-transport-security", "max-age=1")]
    assert probe.scan(headers, "") == set()


def test_any_redirect_away_from_login_is_unsupported() -> None:
    result = probe.Port(1)
    probe.classify(result, [("location", "/elsewhere"), ("location", "/login")], "")
    assert result.redirect == "other"
    assert result.failed == {"/": "UnsupportedRedirect"}


def test_exposure_outranks_inconclusive() -> None:
    leak = probe.Port(1, kind="dashboard", token_shaped=["bearer-value"])
    unknown = probe.Port(2, failed={"/": "TimeoutError"})
    assert probe.verdict([leak, unknown], expect_idle=False) == probe.EXIT_EXPOSED
    listening = probe.Port(3, kind="dashboard")
    assert probe.verdict([listening, unknown], expect_idle=True) == probe.EXIT_EXPOSED
    assert probe.verdict([unknown], expect_idle=True) == probe.EXIT_INCONCLUSIVE


def test_fragment_is_detected_but_not_replayed(
    serve: Serve, targets: list[str], capsys: Capture
) -> None:
    code, report = run(capsys, serve("fragment"))
    assert code == probe.EXIT_EXPOSED
    assert report["ports"][0]["redirect"] == "/login"
    assert "/login" in targets
    assert all(FAKE_TOKEN not in path for path in targets)


@pytest.mark.parametrize("mode", ["short", "short-leak"])
def test_short_login_body_preserves_evidence(
    mode: str, serve: Serve, capsys: Capture
) -> None:
    port = serve(mode)
    code, report = run(capsys, port)
    assert code == (
        probe.EXIT_EXPOSED if mode == "short-leak" else probe.EXIT_INCONCLUSIVE
    )
    assert report["ports"][0]["truncated"] == ["/login"]
