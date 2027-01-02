"""Connected-host browser URL, compose, and watcher regression tests."""

import json
from types import SimpleNamespace
from typing import cast

from control_plane.host import browser_config, cli, render
from control_plane.host import config as host_config
from control_plane.host.paperclip_tools import PaperclipConfig


def test_render_only_does_not_consume_pending_discussions_url_restart(tmp_path):
    config = cast(
        host_config.HostConfig,
        SimpleNamespace(
            state_dir=tmp_path,
            paperclip=SimpleNamespace(public_url="https://new.example.com"),
        ),
    )
    manifest = tmp_path / "discussions" / "runtime.json"
    manifest.parent.mkdir()
    manifest.write_text(
        json.dumps({"paperclip": {"public_url": "https://old.example.com"}})
    )
    assert browser_config.previous_discussions_public_url(config) == (
        True,
        "https://old.example.com",
    )
    # A render-only apply rewrites runtime.json but not the applied marker.
    manifest.write_text(
        json.dumps({"paperclip": {"public_url": "https://new.example.com"}})
    )
    assert (
        browser_config.previous_discussions_public_url(config)[1]
        == "https://old.example.com"
    )
    cli._record_applied_public_url(config, {"discussions_units": ["watch.service"]})
    assert browser_config.previous_discussions_public_url(config) == (
        True,
        "https://new.example.com",
    )


def test_paperclip_compose_aligns_public_auth_and_loopback_origins(tmp_path):
    config = cast(
        host_config.HostConfig,
        SimpleNamespace(
            name="work",
            state_dir=tmp_path,
            paperclip=PaperclipConfig(
                public_url="https://paperclip-work.example.com",
                browser_access=True,
            ),
            hermes=SimpleNamespace(runtime="host"),
        ),
    )
    compose = render.paperclip_compose(
        config, {"paperclip": "paperclip-image", "paperclip_db": "db-image"}
    )
    env = compose["services"]["server"]["environment"]
    assert env["PAPERCLIP_PUBLIC_URL"] == "https://paperclip-work.example.com"
    assert env["PAPERCLIP_AUTH_PUBLIC_BASE_URL"] == "https://paperclip-work.example.com"
    assert (
        env["PAPERCLIP_MANAGED_RUNTIME_PUBLIC_URL"]
        == "https://paperclip-work.example.com"
    )
    assert env["BETTER_AUTH_TRUSTED_ORIGINS"] == "http://127.0.0.1:3100"


def test_discussions_watcher_restarts_on_url_change(monkeypatch):
    calls = []
    monkeypatch.setattr(
        "control_plane.host.cli.subprocess.run",
        lambda command, **kwargs: calls.append(command),
    )
    cli._restart_discussions_on_url_change(
        "systemctl",
        {
            "paperclip_public_url_changed": True,
            "discussions_units": ["watch.service", "watch.timer"],
        },
    )
    assert calls == [
        ["systemctl", "--user", "restart", "watch.service"],
        ["systemctl", "--user", "restart", "watch.timer"],
    ]
    calls.clear()
    cli._restart_discussions_on_url_change(
        "systemctl",
        {
            "paperclip_public_url_changed": False,
            "discussions_units": ["watch.service"],
        },
    )
    assert calls == []
