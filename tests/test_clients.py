"""The shared HTTP clients: pagination never truncates, and no credential leaks."""

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import Mock
from urllib.parse import parse_qs, urlsplit

import pytest

from control_plane.clients.forgejo import ForgejoClient, PageCapExceeded, paginate
from control_plane.clients.http import ClientError, JsonClient, Response
from control_plane.clients.paperclip import (
    PaperclipClient,
    paperclip_from_env,
    paperclip_owner,
)

SECRET = "s3cret-token"  # noqa: S105 -- a fixture value


class Server:
    """A fake Forgejo that clamps `limit` the way MAX_RESPONSE_ITEMS does."""

    def __init__(self, items, *, clamp=50, mode="total"):
        self._spec = (items, clamp, mode)
        self.requests: list[str] = []
        self.auth: list[str | None] = []
        self.redirect_hits = 0
        server = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                parts = urlsplit(self.path)
                server.requests.append(self.path)
                server.auth.append(self.headers.get("Authorization"))
                if parts.path == "/api/v1/moved":
                    self.send_response(302)
                    self.send_header("Location", server.other + "/hit")
                    self.end_headers()
                    return
                if parts.path == "/hit":
                    server.redirect_hits += 1
                if parts.path == "/api/v1/boom":
                    return self.reply(500, {"error": SECRET})
                items, clamp, _mode = server._spec
                query = parse_qs(parts.query)
                page = int(query["page"][0])
                size = min(int(query["limit"][0]), clamp)
                start = (page - 1) * size
                rows = items[start : start + size]
                extra = server.headers_for(page, start, size)
                self.reply(200, rows, extra)

            def reply(self, status, body, extra=None):
                raw = json.dumps(body).encode()
                self.send_response(status)
                for key, value in (extra or {}).items():
                    self.send_header(key, value)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.other = self.origin
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    @property
    def origin(self) -> str:
        return f"http://127.0.0.1:{self.httpd.server_port}"

    def headers_for(self, page, start, size):
        items, _clamp, mode = self._spec
        if mode == "total":
            return {"X-Total-Count": str(len(items))}
        if mode != "link":
            return {}
        if start + size < len(items):
            return {"Link": f'<http://x/?page={page + 1}>; rel="next"'}
        return {"Link": '<http://x/?page=1>; rel="first"'}

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


@pytest.fixture
def serve():
    started = []

    def start(items, **options):
        started.append(Server(items, **options))
        return started[-1]

    yield start
    for server in started:
        server.close()


ITEMS = [{"id": number} for number in range(120)]


@pytest.mark.parametrize("mode", ["total", "link", "none"])
def test_a_server_that_clamps_to_50_still_returns_all_120(serve, mode):
    # Asking for 100 and getting 50 must not look like the last page.
    server = serve(ITEMS, mode=mode)
    client = ForgejoClient(server.origin, SECRET)
    assert paginate(client, "/repos/o/r/pulls?state=all", limit=100) == ITEMS


def test_an_exact_multiple_ends_cleanly(serve):
    server = serve(ITEMS[:100], mode="none")
    assert paginate(ForgejoClient(server.origin, SECRET), "/x") == ITEMS[:100]


def test_an_empty_list_is_returned(serve):
    server = serve([], mode="total")
    assert paginate(ForgejoClient(server.origin, SECRET), "/x") == []
    assert len(server.requests) == 1


def test_the_page_cap_fails_loudly_instead_of_truncating(serve):
    server = serve(ITEMS, mode="link")
    client = ForgejoClient(server.origin, SECRET)
    with pytest.raises(PageCapExceeded, match="more than 2 pages"):
        paginate(client, "/x", limit=50, max_pages=2)
    # Exactly enough pages is not an error.
    assert paginate(client, "/x", limit=50, max_pages=3) == ITEMS


def test_a_server_that_runs_out_short_of_its_total_is_an_error(serve):
    server = serve(ITEMS[:60], mode="total")
    client = ForgejoClient(server.origin, SECRET)

    class Liar(ForgejoClient):
        def request(self, method, path, body=None):
            response = super().request(method, path, body)
            return type(response)(
                response.status,
                response.data,
                {**response.headers, "x-total-count": "120"},
            )

    with pytest.raises(RuntimeError, match="ended at 60 of 120"):
        paginate(Liar(server.origin, SECRET), "/x")
    assert len(paginate(client, "/x")) == 60


REVIEWS = "/repos/o/r/pulls/11/reviews"


def test_hidden_draft_requires_all_published_reviews():
    client = Mock(spec=ForgejoClient)
    rows = [{"id": i, "state": "COMMENT"} for i in range(1, 8)]
    events = [{"type": "review", "review_id": row["id"]} for row in rows]
    total = {"x-total-count": "8"}
    client.request.side_effect = [
        Response(200, rows, total),
        Response(200, [], total),
        Response(200, events, {"x-total-count": "7"}),
        Response(200, [events[0]], {"x-total-count": "1"}),
        Response(200, None, {"x-total-count": "0"}),
    ]
    assert paginate(client, REVIEWS, limit=7) == rows
    client.request.assert_called_with(
        "GET", "/repos/o/r/issues/11/timeline?page=3&limit=7"
    )


def test_hidden_draft_with_open_review_request():
    client = Mock(spec=ForgejoClient)
    rows = [{"id": 1, "state": "APPROVED"}, {"id": 2, "state": "REQUEST_REVIEW"}]
    events = [
        {"type": "review", "review_id": 1},
        {"type": "review_request", "review_id": 2},
    ]
    total = {"x-total-count": "3"}
    client.request.side_effect = [
        Response(200, rows, total),
        Response(200, [], total),
        Response(200, events, {"x-total-count": "2"}),
        Response(200, None, {"x-total-count": "0"}),
    ]
    assert paginate(client, REVIEWS, limit=2) == rows
    client.request.assert_called_with(
        "GET", "/repos/o/r/issues/11/timeline?page=2&limit=2"
    )


def test_missing_published_review_still_blocks_merge():
    client = Mock(spec=ForgejoClient)
    total = {"x-total-count": "2"}
    events = [{"type": "review", "review_id": i} for i in (1, 2)]
    client.request.side_effect = [
        Response(200, [{"id": 1, "state": "APPROVED"}], total),
        Response(200, [], total),
        Response(200, events[:1], {"x-total-count": "1"}),
        Response(200, events[1:], {"x-total-count": "1"}),
        Response(200, [], {"x-total-count": "0"}),
        Response(200, {"id": 2, "state": "REQUEST_CHANGES"}, {}),
    ]
    with pytest.raises(RuntimeError, match="reviews ended at 1 of 2"):
        paginate(client, REVIEWS)


@pytest.mark.parametrize(
    ("detail", "expected"),
    [
        (Response(404, {"message": "GetReviewByID"}, {}), "rows"),
        (Response(500, None, {}), "error"),
    ],
)
def test_leaked_timeline_draft_requires_404_confirmation(detail, expected):
    client = Mock(spec=ForgejoClient)
    rows = [{"id": 1, "state": "APPROVED"}, {"id": 2, "state": "REQUEST_REVIEW"}]
    events = [
        {"type": "review", "review_id": 1},
        {"type": "review_request", "review_id": 2},
        {"type": "review", "review_id": 3},
    ]
    total = {"x-total-count": "3"}
    client.request.side_effect = [
        Response(200, rows, total),
        Response(200, [], total),
        Response(200, events[:2], {"x-total-count": "2"}),
        Response(200, events[2:], {"x-total-count": "1"}),
        Response(200, None, {"x-total-count": "0"}),
        detail,
    ]
    if expected == "rows":
        assert paginate(client, REVIEWS, limit=2) == rows
    else:
        with pytest.raises(RuntimeError, match="reviews ended at 2 of 3"):
            paginate(client, REVIEWS, limit=2)
    client.request.assert_called_with("GET", "/repos/o/r/pulls/11/reviews/3")


def test_short_timeline_cannot_confirm_reviews():
    client = Mock(spec=ForgejoClient)
    total = {"x-total-count": "2"}
    client.request.side_effect = [
        Response(200, [{"id": 1, "state": "APPROVED"}], total),
        Response(200, [], total),
        Response(200, [{"type": "review", "review_id": 1}], total),
    ]
    with pytest.raises(RuntimeError, match="inconsistent timeline count"):
        paginate(client, REVIEWS)


@pytest.mark.parametrize("limit", [0, 101, -1])
def test_limit_is_bounded(limit):
    with pytest.raises(ValueError, match="limit"):
        paginate(JsonClient("http://127.0.0.1:1"), "/x", limit=limit)


def test_paginate_owns_page_and_limit():
    with pytest.raises(ValueError, match="page and limit"):
        paginate(JsonClient("http://127.0.0.1:1"), "/x?page=2")


def test_errors_carry_no_body_or_credential(serve):
    server = serve([])
    client = ForgejoClient(server.origin, SECRET)
    with pytest.raises(ClientError) as raised:
        client.call("/boom")
    assert str(raised.value) == "GET /boom returned HTTP 500"
    assert SECRET not in str(raised.value) + repr(raised.value.args)


def test_a_transport_failure_is_a_client_error():
    with pytest.raises(ClientError, match="GET /x failed"):
        JsonClient("http://127.0.0.1:1", timeout=1).request("GET", "/x")


def test_redirects_are_refused_and_the_token_goes_nowhere_else(serve):
    server = serve([])
    other = serve([])
    server.other = other.origin
    client = ForgejoClient(server.origin, SECRET)
    assert client.request("GET", "/moved").status == 302
    with pytest.raises(ClientError, match="returned HTTP 302"):
        client.call("/moved")
    assert other.requests == []


def test_sandbox_api_refuses_redirects_and_forwards_no_credentials(serve):
    from control_plane.sandbox.services import Api, ApiError

    server = serve([])
    other = serve([])
    server.other = other.origin
    api = Api(server.origin)
    api.authenticate("owner", SECRET)
    with pytest.raises(ApiError, match="returned HTTP 302"):
        api.call("/api/v1/moved")
    assert other.requests == []


def test_only_http_and_https_origins_and_plain_paths_are_accepted():
    for origin in ("file:///etc", "ftp://x", "x"):
        with pytest.raises(ValueError, match="http or https"):
            JsonClient(origin)
    client = JsonClient("http://127.0.0.1:1")
    for path in ("//evil.example/x", "http://evil.example/x", "x"):
        with pytest.raises(ValueError, match="single slash"):
            client.request("GET", path)


def test_auth_headers(serve):
    server = serve(ITEMS[:1], mode="none")
    paginate(ForgejoClient(server.origin, SECRET), "/x")
    PaperclipClient(server.origin, SECRET).request("GET", "/api/v1/x?page=1&limit=1")
    assert server.auth[0] == f"token {SECRET}"
    assert server.auth[-1] == f"Bearer {SECRET}"


def test_clients_is_a_leaf_package():
    import ast
    import pathlib

    import control_plane.clients

    for path in pathlib.Path(control_plane.clients.__file__).parent.glob("*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            names = (
                [a.name for a in node.names]
                if isinstance(node, ast.Import)
                else [node.module or ""]
                if isinstance(node, ast.ImportFrom)
                else []
            )
            for name in names:
                assert not name.startswith("control_plane") or name.startswith(
                    "control_plane.clients"
                ), f"{path.name} imports {name}"


def test_forge_pages_forwards_custom_ca_over_https(tmp_path, serve):
    import shutil
    import ssl
    import subprocess

    from control_plane.sandbox import forge
    from control_plane.sandbox.services import Api

    openssl = shutil.which("openssl")
    assert openssl is not None
    cert = tmp_path / "ca.pem"
    key = tmp_path / "ca.key"
    subprocess.run(  # noqa: S603 -- fixed openssl command for ephemeral test cert
        [
            openssl,
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-keyout",
            str(key),
            "-out",
            str(cert),
            "-days",
            "1",
            "-subj",
            "/CN=127.0.0.1",
            "-addext",
            "subjectAltName=IP:127.0.0.1",
        ],
        check=True,
        capture_output=True,
    )
    server = serve(ITEMS[:60], clamp=25, mode="total")
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(certfile=str(cert), keyfile=str(key))
    server.httpd.socket = ctx.wrap_socket(server.httpd.socket, server_side=True)
    https_origin = f"https://127.0.0.1:{server.httpd.server_port}"

    api = Api(https_origin, cert=cert)
    api.headers["Authorization"] = f"token {SECRET}"
    repo = forge.Repository(api, "campo-team", "demo", "sync")
    assert repo.pages("/pulls") == ITEMS[:60]

    untrusted = Api(https_origin)
    untrusted.headers["Authorization"] = f"token {SECRET}"
    with pytest.raises(ClientError):
        forge.Repository(untrusted, "campo-team", "demo", "sync").pages("/pulls")


@pytest.mark.parametrize("suffix", ["", "/api/"])
def test_paperclip_owner_keeps_cookies_and_refuses_redirects(monkeypatch, suffix):
    seen: list[tuple[str, str, str | None]] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            if length:
                self.rfile.read(length)
            seen.append(("POST", self.path, self.headers.get("Origin")))
            raw = b'{"ok":true}'
            self.send_response(200)
            self.send_header("Set-Cookie", "session=owner-cookie; Path=/")
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self):
            seen.append(("GET", self.path, self.headers.get("Cookie")))
            if self.path == "/moved":
                self.send_response(302)
                self.send_header("Location", "/elsewhere")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            raw = b'{"id":"co-1"}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        origin = f"http://127.0.0.1:{httpd.server_port}"
        monkeypatch.setenv("PAPERCLIP_API_URL", origin + suffix)
        monkeypatch.setenv("PAPERCLIP_OWNER_EMAIL", "owner@example.test")
        monkeypatch.setenv("PAPERCLIP_OWNER_PASSWORD", "pw")
        call = paperclip_from_env()
        assert call("/api/companies") == {"id": "co-1"}
        with pytest.raises(ClientError, match="HTTP 302"):
            paperclip_owner(origin, "owner@example.test", "pw")("/moved")
    finally:
        httpd.shutdown()
        httpd.server_close()

    assert seen[0] == ("POST", "/api/auth/sign-in/email", origin)
    assert seen[1] == ("GET", "/api/companies", "session=owner-cookie")


def test_paperclip_owner_retries_http_429_and_caps_wait(monkeypatch):
    import time

    from control_plane.clients import paperclip as pc

    sleeps: list[float] = []
    responses: list[tuple[int, dict[str, str], bytes]] = [
        (429, {"Retry-After": "4"}, b"{}"),
        (429, {"X-Retry-After": "99"}, b"{}"),
        (200, {}, b"{}"),
    ]

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):  # noqa: A002
            return

        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            self.rfile.read(length)
            code, hdrs, raw = responses.pop(0)
            self.send_response(code)
            for k, v in hdrs.items():
                self.send_header(k, v)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    monkeypatch.setattr(time, "sleep", sleeps.append)
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    try:
        origin = f"http://127.0.0.1:{httpd.server_port}"
        pc.paperclip_owner(origin, "owner@example.test", "pw")
        assert sleeps == [4.0, pc.SIGN_IN_RATE_LIMIT_MAX_WAIT_SECONDS]
        assert pc.sign_in_retry_delay({}) == pc.SIGN_IN_RATE_LIMIT_DEFAULT_WAIT_SECONDS
        responses[:] = [
            (429, {}, b"{}"),
            (429, {}, b"{}"),
            (429, {}, b"{}"),
        ]
        sleeps.clear()
        with pytest.raises(ClientError, match="HTTP 429"):
            pc.paperclip_owner(origin, "owner@example.test", "pw")
        assert sleeps == [
            pc.SIGN_IN_RATE_LIMIT_DEFAULT_WAIT_SECONDS,
            pc.SIGN_IN_RATE_LIMIT_DEFAULT_WAIT_SECONDS,
        ]
    finally:
        httpd.shutdown()
        httpd.server_close()
