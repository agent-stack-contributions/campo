"""Edge-case unit tests for connected-host private HTTPS routes."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest

from control_plane.host import browser, browser_config
from control_plane.host import config as host_config
from control_plane.host.paperclip_tools import PaperclipConfig


def _caddy_root(path: Path) -> Path:
    root = path / "caddy"
    (root / "sites").mkdir(parents=True)
    (root / "Caddyfile").write_text(
        "(campo_browser) {\n}\nimport sites/*.caddy\n", encoding="utf-8"
    )
    return root


def _host_cfg(
    tmp_path: Path,
    root: Path,
    *,
    name: str = "work",
    enabled: bool = True,
    port: int = 3100,
) -> host_config.HostConfig:
    state = tmp_path / "state"
    state.mkdir(exist_ok=True)
    access = {
        "domain": "example.com",
        "port": 443,
        "caddy_directory": str(root),
    }
    return cast(
        host_config.HostConfig,
        SimpleNamespace(
            name=name,
            state_dir=state,
            paperclip=PaperclipConfig(
                port=port,
                public_url=f"https://paperclip-{name}.example.com",
                browser_access=enabled,
            ),
            browser_access=access if enabled else None,
        ),
    )


def _serve_health(
    payload: str, status: int = 200
) -> tuple[HTTPServer, threading.Thread]:
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            data = payload.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, _fmt: str, *_args: object) -> None:
            return

    server = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread


@pytest.mark.parametrize(
    ("body", "status", "expected_ok", "fragment"),
    [
        ('{"status": "ok", "bootstrapStatus": "ready"}', 200, True, "ready"),
        (
            '{"status": "ok", "bootstrapStatus": "bootstrap_pending"}',
            200,
            False,
            "bootstrap_pending",
        ),
        ('{"status": "error", "bootstrapStatus": "ready"}', 200, False, "error"),
        ('["not", "an", "object"]', 200, False, "not an object"),
        ("{}", 503, False, "503"),
    ],
)
def test_paperclip_health_contract(
    tmp_path: Path, body: str, status: int, expected_ok: bool, fragment: str
) -> None:
    server, thread = _serve_health(body, status)
    try:
        cfg = _host_cfg(tmp_path, _caddy_root(tmp_path), port=server.server_port)
        ok, detail = browser.paperclip_health(cfg)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
    assert ok is expected_ok
    assert fragment in detail


def test_preflight_refuses_moving_onto_foreign_fragment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    old_root = _caddy_root(tmp_path / "old")
    new_root = _caddy_root(tmp_path / "new")
    old_cfg = _host_cfg(tmp_path, old_root)
    browser.write_record(old_cfg)
    (old_root / "sites" / "campo-host.work.caddy").write_text(
        browser.owner(old_cfg), encoding="utf-8"
    )
    foreign = new_root / "sites" / "campo-host.work.caddy"
    foreign.write_text("# Campo connected host /other/site\n", encoding="utf-8")

    new_cfg = _host_cfg(tmp_path, new_root)
    monkeypatch.setattr(
        browser, "paperclip_health", lambda *_a, **_k: (True, "HTTP 200")
    )
    monkeypatch.setattr(
        "control_plane.common.browser_access.directory",
        lambda access: Path(access["caddy_directory"]),
    )
    with pytest.raises(RuntimeError, match="does not belong to this host"):
        browser.preflight(new_cfg)
    assert foreign.read_text(encoding="utf-8").startswith(
        "# Campo connected host /other/site\n"
    )


def test_offline_route_removal_warns_and_clears_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _caddy_root(tmp_path)
    cfg = _host_cfg(tmp_path, root)
    browser.write_record(cfg)
    fragment = root / "sites" / "campo-host.work.caddy"
    fragment.write_text(browser.owner(cfg) + "example.com {}\n", encoding="utf-8")
    monkeypatch.setattr(
        "control_plane.common.browser_access.admin_available", lambda _root: False
    )

    off = _host_cfg(tmp_path, root, enabled=False)
    applied: list[bool] = []
    browser.apply_live(off, lambda: applied.append(True))

    assert applied == [True]
    assert not fragment.exists()
    assert not browser.record_path(off).exists()
    assert "may remain until Caddy restarts" in capsys.readouterr().err


def test_rename_refusal_blocks_changing_name_with_active_record(
    tmp_path: Path,
) -> None:
    root = _caddy_root(tmp_path)
    old_cfg = _host_cfg(tmp_path, root, name="work")
    browser.write_record(old_cfg)
    renamed = _host_cfg(tmp_path, root, name="other")
    with pytest.raises(RuntimeError, match="name or state directory changed"):
        browser.preflight(renamed)


def test_orphan_fragment_refusal_blocks_adoption(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _caddy_root(tmp_path)
    cfg = _host_cfg(tmp_path, root)
    (root / "sites" / "campo-host.work.caddy").write_text(
        "# stray fragment\n", encoding="utf-8"
    )
    monkeypatch.setattr(
        browser, "paperclip_health", lambda *_a, **_k: (True, "HTTP 200")
    )
    with pytest.raises(RuntimeError, match="exists without"):
        browser.preflight(cfg)


def test_resolve_host_skips_broken_connections_when_disabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    connections = tmp_path / "campo" / "connections.yml"
    connections.parent.mkdir(parents=True)
    connections.write_text("access: [broken\n", encoding="utf-8")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))

    disabled = PaperclipConfig(browser_access=False)
    paperclip, access = browser_config.resolve_host("work", disabled, True)
    assert paperclip == disabled
    assert access is None

    enabled = PaperclipConfig(browser_access=True)
    with pytest.raises(ValueError, match="Could not read browser access settings"):
        browser_config.resolve_host("work", enabled, True)


def test_resolve_host_rejects_missing_access_when_enabled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    enabled = PaperclipConfig(browser_access=True)
    with pytest.raises(ValueError, match="access is missing"):
        browser_config.resolve_host("work", enabled, True)


def test_paperclip_health_reports_network_error(tmp_path: Path) -> None:
    server, thread = _serve_health("{}", 200)
    port = server.server_port
    server.shutdown()
    server.server_close()
    thread.join(timeout=5)
    cfg = _host_cfg(tmp_path, _caddy_root(tmp_path), port=port)
    ok, detail = browser.paperclip_health(cfg)
    assert ok is False
    assert detail


def test_preflight_refuses_foreign_old_record_fragment(
    tmp_path: Path,
) -> None:
    root = _caddy_root(tmp_path)
    cfg = _host_cfg(tmp_path, root)
    browser.write_record(cfg)
    fragment = root / "sites" / "campo-host.work.caddy"
    fragment.write_text("# Campo connected host /someone/else\n", encoding="utf-8")
    record = json.loads(browser.record_path(cfg).read_text(encoding="utf-8"))
    assert record["owner"] == browser.owner(cfg)
    with pytest.raises(RuntimeError, match="does not belong to this host"):
        browser.preflight(_host_cfg(tmp_path, root, enabled=False))
