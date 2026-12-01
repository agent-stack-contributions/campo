"""Sandbox browser URLs, native origins and transactional route updates."""

import subprocess
from unittest.mock import Mock

import pytest

from sandbox import access, install, settings


def test_browser_urls_keep_app_origins_and_internal_bindings_separate(tmp_path):
    config = settings.browser_access(
        {"domain": "sandbox.example.com", "port": 8443, "caddy_directory": "proxy"},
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


def test_untrusted_domain_is_rejected(tmp_path):
    with pytest.raises(ValueError, match=r"access.domain"):
        settings.browser_access(
            {"domain": "example.com/escape", "caddy_directory": "proxy"}, tmp_path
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
