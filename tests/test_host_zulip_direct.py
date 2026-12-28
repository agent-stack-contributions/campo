"""Direct Zulip checks must fail rather than accept a sign-in page."""

import http.server
import threading
import urllib.error
import urllib.request
from email.message import Message
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest

from control_plane.host import cli, config, zulip_health
from tests.test_host_zulip_sso import _write_yaml, _zulip_raw


@pytest.mark.parametrize(
    ("status", "body"),
    [
        (200, b'{"result":"success","msg":"\xff"}'),
        (200, b"<html>login"),
        (200, b'{"result":"error"}'),
        (200, b"{}"),
        (201, b'{"result":"success"}'),
        (403, b""),
        (503, b""),
        (302, b""),
        (None, b""),
    ],
)
def test_direct_probe_failures(
    monkeypatch: pytest.MonkeyPatch, status: int | None, body: bytes
) -> None:
    url = "https://chat.example.com/api/v1/server_settings"
    opener = MagicMock()
    if status is None:
        opener.open.side_effect = urllib.error.URLError("connection refused")
    elif status >= 300:
        headers = Message()
        headers["cf-access-domain"] = "team.cloudflareaccess.com"
        headers["Location"] = "https://accounts.google.com/login"
        opener.open.side_effect = urllib.error.HTTPError(
            url, status, "error", headers, None
        )
    else:
        response = opener.open.return_value.__enter__.return_value
        response.status = status
        response.read.return_value = body
    monkeypatch.setattr(urllib.request, "build_opener", lambda *_args: opener)
    ok, _ = zulip_health.zulip_server_health(url, public_url="https://chat.example.com")
    assert not ok
    opener.open.assert_called_once()


def test_no_redirect_handler_stops_real_302_and_rejects_plain_http() -> None:
    hits = 0

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            nonlocal hits
            hits += 1
            self.send_response(302)
            self.send_header(
                "Location", "https://team.cloudflareaccess.com/cdn-cgi/access/login"
            )
            self.end_headers()

        def log_message(self, _format: str, *_args: Any) -> None:
            return None

    server = http.server.HTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        port = server.server_address[1]
        ok, detail = zulip_health.zulip_server_health(
            f"http://127.0.0.1:{port}/api/v1/server_settings"
        )
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
    assert hits == 1
    assert ok is False
    assert "HTTP 302" in detail


def test_doctor_survives_host_header_error_without_public_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    raw = _zulip_raw(tmp_path, internal_url="http://127.0.0.1:8080")
    cfg = config.load(_write_yaml(tmp_path / "header.yml", raw))
    monkeypatch.setattr(cli, "_http_health", lambda _url: (True, "HTTP 200"))
    extract = MagicMock(side_effect=RuntimeError("cannot build Host header"))
    monkeypatch.setattr(zulip_health, "extract_host_header", extract)
    opener = MagicMock()
    monkeypatch.setattr(urllib.request, "build_opener", lambda *_args: opener)

    results = {r.component: r for r in cli.run_doctor(cfg)}

    extract.assert_called_once()
    opener.open.assert_not_called()
    assert not results["zulip"].ok
    assert "cannot build Host header" in results["zulip"].detail
    assert results["paperclip"].ok
    assert "hermes:lead" in results


@pytest.mark.parametrize("token", ["NaN", "Infinity", "-Infinity"])
def test_doctor_rejects_nonfinite_numbers_without_public_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, token: str
) -> None:
    direct = "http://127.0.0.1:8080"
    raw = _zulip_raw(tmp_path, internal_url=direct)
    cfg = config.load(_write_yaml(tmp_path / "numbers.yml", raw))
    monkeypatch.setattr(cli, "_http_health", lambda _url: (True, "HTTP 200"))
    opener = MagicMock()
    response = opener.open.return_value.__enter__.return_value
    response.status = 200
    response.read.return_value = f'{{"result":"success","value":{token}}}'.encode()
    monkeypatch.setattr(urllib.request, "build_opener", lambda *_args: opener)

    results = {r.component: r for r in cli.run_doctor(cfg)}

    opener.open.assert_called_once()
    assert opener.open.call_args.args[0].full_url == f"{direct}/api/v1/server_settings"
    assert not results["zulip"].ok
    assert "non-JSON" in results["zulip"].detail
    assert results["paperclip"].ok
    assert "hermes:lead" in results
