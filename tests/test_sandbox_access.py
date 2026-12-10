"""Sandbox browser URLs, native origins and transactional route updates."""

import argparse
import io
import json
import socket
import ssl
import subprocess
from unittest.mock import MagicMock, Mock

import pytest

from control_plane.sandbox import access, cli, health, install, settings


def test_browser_urls_keep_app_origins_and_internal_bindings_separate(tmp_path):
    config = settings.browser_access(
        {
            "domain": "sandbox.example.com",
            "port": 8443,
            "caddy_directory": "proxy",
        },
        tmp_path,
    )
    links = access.urls("work", config)
    assert links["home"] == "https://open-work.sandbox.example.com:8443"
    ports = {"paperclip": 3100, "forgejo": 3300, "zulip": 45000}
    services = install.config(ports, links)["stack_components"]
    assert services["paperclip"]["browser_endpoint"] == links["paperclip"]
    assert services["paperclip"]["endpoint"] == "http://127.0.0.1:3100"
    assert services["forgejo"]["browser_endpoint"] == links["forgejo"]
    assert services["zulip"]["hostname"] == "zulip-work.sandbox.example.com:8443"
    assert (
        services["zulip"]["endpoint"] == "https://zulip-work.sandbox.example.com:45000"
    )
    sites = access.render("work", links, ports, tmp_path / "ca.pem")
    assert "reverse_proxy https://127.0.0.1:45000" in sites
    assert "tls_server_name zulip-work.sandbox.example.com" in sites
    assert "tls_trust_pool file" in sites
    assert "tls_insecure_skip_verify" not in sites
    assert all(url in sites for url in links.values())


def test_credentials_show_private_landing_page_and_all_app_urls(
    tmp_path, monkeypatch, capsys
):
    browser = {"domain": "sandbox.example.com", "port": 8443}
    lab = cli.Sandbox("unused-lima", tmp_path, "campo-work")
    lab.state.write_text(json.dumps({"access": browser}))
    guest = Mock()
    monkeypatch.setattr(lab, "guest", guest)

    cli.dispatch(lab, argparse.Namespace(action="credentials", name="work"))

    output = capsys.readouterr().out
    for url in access.urls("work", browser).values():
        assert url in output
    guest.assert_called_once_with("cat", f"{cli.GUEST}/private/credentials.txt")


def test_untrusted_domain_is_rejected(tmp_path):
    with pytest.raises(ValueError, match=r"access.domain"):
        settings.browser_access(
            {"domain": "example.com/escape", "caddy_directory": "proxy"}, tmp_path
        )


def test_forwarded_zulip_uses_loopback_with_browser_tls_name(monkeypatch):
    browser_host = "zulip-work.sandbox.example.com"
    plain = MagicMock()
    plain.__enter__.return_value = plain
    connect = Mock(return_value=plain)
    tls = Mock()
    tls.makefile.return_value = io.BytesIO(
        b'HTTP/1.1 200 OK\r\nConnection: close\r\n\r\n{"zulip_version":"1"}'
    )
    context = Mock()
    context.wrap_socket.return_value = tls
    monkeypatch.setattr(socket, "create_connection", connect)
    monkeypatch.setattr(ssl, "create_default_context", Mock(return_value=context))
    monkeypatch.setattr(health, "ENDPOINTS", {"zulip": health.ENDPOINTS["zulip"]})

    health.check_forwarded({"zulip": 45000}, "guest cert", browser_host)

    connect.assert_called_once_with(("127.0.0.1", 45000), timeout=5)
    context.wrap_socket.assert_called_once_with(plain, server_hostname=browser_host)
    assert (
        b"Host: zulip-work.sandbox.example.com:45000\r\n"
        in tls.sendall.call_args.args[0]
    )


def test_routes_reload_once_and_restore_files_when_reload_fails(tmp_path, monkeypatch):
    sites = tmp_path / "sites"
    sites.mkdir()
    config = {
        "domain": "sandbox.example.com",
        "port": 8443,
        "caddy_directory": str(tmp_path),
    }
    ports = {"paperclip": 3100, "forgejo": 3300, "zulip": 45000}
    monkeypatch.setattr(access, "directory", lambda _config: tmp_path)
    monkeypatch.setattr(access, "admin_available", lambda _root: True)
    reload_ = Mock()
    monkeypatch.setattr(subprocess, "run", reload_)
    access.sync("work", config, "original", ports, "sandbox cert")
    fragment = sites / "campo-work.caddy"
    ca = sites / "campo-work.crt"
    before = fragment.read_bytes()
    access.sync("work", config, "original", ports, "sandbox cert")
    reload_.assert_called_once()
    with pytest.raises(RuntimeError, match="belongs to another sandbox"):
        access.sync("work", config, "other", ports)
    reload_.side_effect = subprocess.CalledProcessError(1, ["caddy"])
    with pytest.raises(RuntimeError, match="Could not reload"):
        access.sync("work", config, "original", ports)
    assert fragment.read_bytes() == before
    assert ca.read_text() == "sandbox cert"
    reload_.side_effect = None
    access.sync("work", config, "original", ports)
    assert not list(sites.iterdir())


@pytest.mark.parametrize("stale_socket", [False, True])
def test_withdraw_routes_with_caddy_offline(
    tmp_path, monkeypatch, capsys, stale_socket
):
    monkeypatch.chdir(tmp_path)
    sites = tmp_path / "sites"
    sites.mkdir()
    (sites / "campo-work.caddy").write_text("# Campo sandbox original\n")
    (sites / "campo-work.crt").write_text("sandbox cert")
    if stale_socket:
        with socket.socket(socket.AF_UNIX) as admin:
            admin.bind("admin.sock")
    reload_ = Mock()
    monkeypatch.setattr(subprocess, "run", reload_)
    config = {
        "caddy_directory": ".",
        "domain": "sandbox.example.com",
        "port": 8443,
    }

    access.sync("work", config, "original", {})

    assert not list(sites.iterdir())
    assert "Removed the saved browser routes" in capsys.readouterr().err
    reload_.assert_not_called()


def test_withdraw_routes_after_caddy_directory_removal(tmp_path):
    config = {"caddy_directory": str(tmp_path / "removed")}
    access.sync("work", config, "original", {})
