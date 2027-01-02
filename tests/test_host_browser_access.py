"""Connected-host private HTTPS route lifecycle and safety tests."""

import json
import subprocess
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from control_plane.common import browser_access as routes
from control_plane.host import browser, browser_config, cli
from control_plane.host import config as host_config
from control_plane.host.paperclip_tools import PaperclipConfig


def _config(  # noqa: PLR0913 -- concise test configuration variants
    tmp_path, root, *, name="work", enabled=True, domain="example.com", port=443
):
    state = tmp_path / "state"
    state.mkdir(exist_ok=True)
    access = None
    public_url = "http://127.0.0.1:3100"
    if enabled:
        access = {
            "domain": domain,
            "port": port,
            "caddy_directory": str(root),
        }
        public_url = routes.urls(name, access, routes.HOST_SERVICES)["paperclip"]
    return SimpleNamespace(
        name=name,
        state_dir=state,
        paperclip=PaperclipConfig(
            public_url=public_url,
            browser_access=enabled,
        ),
        browser_access=access,
    )


def _root(tmp_path, name="caddy"):
    root = tmp_path / name
    (root / "sites").mkdir(parents=True)
    (root / "Caddyfile").write_text("")
    return root


@pytest.fixture
def route_env(tmp_path, monkeypatch):
    root = _root(tmp_path)
    monkeypatch.setattr(
        routes, "directory", lambda config: Path(config["caddy_directory"])
    )
    monkeypatch.setattr(routes, "admin_available", lambda _root: True)
    monkeypatch.setattr(
        "control_plane.common.browser_access.subprocess.run",
        lambda *args, **kwargs: None,
    )
    monkeypatch.setattr(browser, "paperclip_health", lambda _config: (True, "ready"))
    return root


def _register(config):
    browser.preflight(config)
    browser.apply_live(config, lambda: None)


def test_register_update_and_remove_use_only_recorded_host_routes(tmp_path, route_env):
    config = _config(tmp_path, route_env)
    _register(config)
    fragment = route_env / "sites" / "campo-host.work.caddy"
    record = tmp_path / "state" / "browser_access.json"
    assert fragment.is_file()
    assert record.is_file()
    contents = fragment.read_text()
    assert "https://open-work.example.com" in contents
    assert "https://paperclip-work.example.com" in contents
    assert "zulip-work" not in contents
    assert "forgejo-work" not in contents
    assert ":443" not in contents
    config.browser_access = {
        "domain": "new.example.com",
        "port": 8443,
        "caddy_directory": str(route_env),
    }
    config.paperclip = replace(
        config.paperclip, public_url="https://paperclip-work.new.example.com:8443"
    )
    browser.apply_live(config, lambda: None)
    assert "https://paperclip-work.new.example.com:8443" in fragment.read_text()
    assert json.loads(record.read_text())["public_url"] == config.paperclip.public_url
    # Disabling does not need the connections.yml access block anymore.
    config.paperclip = replace(config.paperclip, browser_access=False)
    config.browser_access = None
    browser.apply_live(config, lambda: None)
    assert not fragment.exists()
    assert not record.exists()


def test_unclaimed_instance_is_refused_before_route_or_record_writes(
    tmp_path, route_env, monkeypatch
):
    config = _config(tmp_path, route_env)
    monkeypatch.setattr(
        browser, "paperclip_health", lambda _config: (False, "not ready")
    )
    with pytest.raises(RuntimeError, match="claimed its first admin"):
        browser.preflight(config)
    assert not (route_env / "sites" / "campo-host.work.caddy").exists()
    assert not (tmp_path / "state" / "browser_access.json").exists()


def test_apply_live_refuses_unclaimed_instance_before_apply_callback(
    tmp_path, route_env, monkeypatch
):
    config = _config(tmp_path, route_env)
    monkeypatch.setattr(
        browser, "paperclip_health", lambda _config: (False, "not ready")
    )
    calls = []
    with pytest.raises(RuntimeError, match="claimed its first admin"):
        browser.apply_live(config, lambda: calls.append("apply"))
    assert calls == []
    assert not (route_env / "sites" / "campo-host.work.caddy").exists()


def test_handwritten_and_sandbox_collisions_are_named_in_both_directions(
    tmp_path, route_env, monkeypatch
):
    config = _config(tmp_path, route_env)
    handwritten = route_env / "sites" / "handwritten.caddy"
    handwritten.write_text(
        "https://open-work.example.com {\n  reverse_proxy 127.0.0.1:9\n}\n"
    )
    with pytest.raises(RuntimeError, match=r"handwritten\.caddy"):
        browser.preflight(config)
    handwritten.write_text("open-work.example.com # hand-written duplicate\n")
    with pytest.raises(RuntimeError, match=r"handwritten\.caddy"):
        browser.preflight(config)
    handwritten.unlink()
    _register(config)
    with pytest.raises(RuntimeError, match=r"campo-host\.work\.caddy"):
        routes.publish(
            "work",
            config.browser_access,
            "# Campo sandbox original\n",
            {"paperclip": 3100, "zulip": 45000, "forgejo": 3300},
            certificate="sandbox cert",
        )
    other = _config(tmp_path, route_env, name="other")
    other.state_dir = tmp_path / "other-state"
    other.state_dir.mkdir()
    # A sandbox created first must also block a later host with the same names.
    sandbox_root = _root(tmp_path, "sandbox-caddy")
    sandbox_access = {
        "domain": "example.com",
        "port": 443,
        "caddy_directory": str(sandbox_root),
    }
    routes.publish(
        "other",
        sandbox_access,
        "# Campo sandbox original\n",
        {"paperclip": 3100, "zulip": 45000, "forgejo": 3300},
        certificate="sandbox cert",
    )
    other.browser_access["caddy_directory"] = str(sandbox_root)
    other.paperclip = replace(
        other.paperclip,
        public_url=routes.urls("other", other.browser_access, routes.HOST_SERVICES)[
            "paperclip"
        ],
    )
    with pytest.raises(RuntimeError, match=r"campo-other\.caddy"):
        browser.preflight(other)


def test_invalid_prefixed_dns_label_and_trailing_hyphen_are_rejected(tmp_path):
    access = {
        "domain": "example.com",
        "port": 443,
        "caddy_directory": str(tmp_path),
    }
    with pytest.raises(ValueError, match="invalid DNS label"):
        browser_config.resolve(
            "a" * 60,
            PaperclipConfig(browser_access=True),
            access,
        )
    with pytest.raises(ValueError, match="invalid DNS label"):
        browser_config.resolve(
            "bad-",
            PaperclipConfig(browser_access=True),
            access,
        )


def test_explicit_public_url_origin_conflict_and_normalized_match(tmp_path):
    access = {
        "domain": "example.com",
        "port": 443,
        "caddy_directory": str(tmp_path),
    }
    conflict = PaperclipConfig(
        public_url="https://other.example.com", browser_access=True
    )
    with pytest.raises(ValueError, match="conflicts"):
        browser_config.resolve("work", conflict, access, public_url_explicit=True)
    matching = PaperclipConfig(
        public_url="https://paperclip-work.example.com:443/", browser_access=True
    )
    resolved, _ = browser_config.resolve(
        "work", matching, access, public_url_explicit=True
    )
    assert resolved.public_url == "https://paperclip-work.example.com"


def test_load_rejects_an_explicit_conflicting_public_url(tmp_path, monkeypatch):
    xdg = tmp_path / "xdg"
    connections = xdg / "campo" / "connections.yml"
    connections.parent.mkdir(parents=True)
    connections.write_text(
        f"access:\n  domain: example.com\n  port: 443\n  caddy_directory: {tmp_path}\n"
    )
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg))
    source = Path("examples/host/connected-vm.yml").read_text()
    source = source.replace("name: dev-vm", "name: work")
    source = source.replace(
        "  public_url: http://127.0.0.1:3100\n",
        "  public_url: https://other.example.com\n  browser_access: true\n",
    )
    path = tmp_path / "host.yml"
    path.write_text(source)
    with pytest.raises(ValueError, match="conflicts"):
        host_config.load(path)


def test_missing_access_on_is_an_error_but_maintenance_load_skips_it(
    tmp_path, monkeypatch
):
    xdg = tmp_path / "xdg"
    connections = xdg / "campo" / "connections.yml"
    connections.parent.mkdir(parents=True)
    connections.write_text("access: [broken\n")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg))
    source = Path("examples/host/connected-vm.yml").read_text()
    source = source.replace(
        "  public_url: http://127.0.0.1:3100\n",
        "  browser_access: true\n",
    )
    path = tmp_path / "host.yml"
    path.write_text(source)
    with pytest.raises(ValueError, match="browser_access: false"):
        host_config.load(path)
    loaded = host_config.load(path, resolve_browser_access=False)
    assert loaded.paperclip.browser_access is True
    assert loaded.browser_access is None


def test_malformed_access_allows_disabled_host_and_maintenance_loads(
    tmp_path, monkeypatch
):
    xdg = tmp_path / "xdg"
    connections = xdg / "campo" / "connections.yml"
    connections.parent.mkdir(parents=True)
    connections.write_text("access: [broken\n")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg))
    path = tmp_path / "host.yml"
    path.write_text(Path("examples/host/connected-vm.yml").read_text())
    loaded = host_config.load(path)
    assert loaded.paperclip.browser_access is False
    assert loaded.browser_access is None
    maintenance = host_config.load(path, resolve_browser_access=False)
    assert maintenance.paperclip.browser_access is False


@pytest.mark.parametrize("contents", [None, "access: [broken\n"])
def test_maintenance_commands_ignore_missing_or_broken_connections(
    tmp_path, monkeypatch, contents
):
    xdg = tmp_path / "xdg"
    if contents is not None:
        connections = xdg / "campo" / "connections.yml"
        connections.parent.mkdir(parents=True)
        connections.write_text(contents)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg))
    source = Path("examples/host/connected-vm.yml").read_text()
    source = source.replace(
        "  public_url: http://127.0.0.1:3100\n",
        "  browser_access: true\n",
    )
    path = tmp_path / "host.yml"
    path.write_text(source)
    calls: list[str | tuple[str, bool, bool]] = []
    monkeypatch.setattr(
        cli, "prune_dumps", lambda _config, _apply: calls.append("prune")
    )
    monkeypatch.setattr(
        cli,
        "prune_archives",
        lambda _config, apply, duplicates: calls.append(
            ("archives", apply, duplicates)
        ),
    )
    cli.main(["prune-dumps", str(path)])
    cli.main(["prune-archives", str(path), "--apply", "--duplicates"])
    assert calls == ["prune", ("archives", True, True)]


def test_malformed_record_deletes_nothing(tmp_path, route_env):
    config = _config(tmp_path, route_env)
    _register(config)
    fragment = route_env / "sites" / "campo-host.work.caddy"
    before = fragment.read_bytes()
    record = tmp_path / "state" / "browser_access.json"
    record.write_text("{not json")
    config.paperclip = replace(config.paperclip, browser_access=False)
    config.browser_access = None
    with pytest.raises(RuntimeError, match="nothing was deleted"):
        browser.apply_live(config, lambda: None)
    assert fragment.read_bytes() == before
    assert record.read_text() == "{not json"


def test_malformed_record_identity_deletes_nothing(tmp_path, route_env):
    config = _config(tmp_path, route_env)
    _register(config)
    fragment = route_env / "sites" / "campo-host.work.caddy"
    before = fragment.read_bytes()
    record = tmp_path / "state" / "browser_access.json"
    value = json.loads(record.read_text())
    value["owner"] = "# another owner\n"
    record.write_text(json.dumps(value))
    config.paperclip = replace(config.paperclip, browser_access=False)
    config.browser_access = None
    with pytest.raises(RuntimeError, match="nothing was deleted"):
        browser.apply_live(config, lambda: None)
    assert fragment.read_bytes() == before


def test_reload_failure_restores_fragment_and_record_then_retry(
    tmp_path, route_env, monkeypatch
):
    config = _config(tmp_path, route_env)
    _register(config)
    fragment = route_env / "sites" / "campo-host.work.caddy"
    record = tmp_path / "state" / "browser_access.json"
    old_fragment = fragment.read_bytes()
    old_record = record.read_bytes()
    config.browser_access = {
        "domain": "new.example.com",
        "port": 443,
        "caddy_directory": str(route_env),
    }
    config.paperclip = replace(
        config.paperclip, public_url="https://paperclip-work.new.example.com"
    )

    def fail_reload(*args, **kwargs):
        raise subprocess.CalledProcessError(1, ["caddy"])

    monkeypatch.setattr(
        "control_plane.common.browser_access.subprocess.run", fail_reload
    )
    with pytest.raises(RuntimeError, match=r"loopback.*rerun"):
        browser.apply_live(config, lambda: None)
    assert fragment.read_bytes() == old_fragment
    assert record.read_bytes() == old_record
    monkeypatch.setattr(
        "control_plane.common.browser_access.subprocess.run",
        lambda *args, **kwargs: None,
    )
    browser.apply_live(config, lambda: None)
    assert b"new.example.com" in fragment.read_bytes()
    assert json.loads(record.read_text())["public_url"] == config.paperclip.public_url


def test_caddy_directory_move_rolls_back_new_and_old_routes_on_record_failure(
    tmp_path, route_env, monkeypatch
):
    config = _config(tmp_path, route_env)
    _register(config)
    old_fragment = route_env / "sites" / "campo-host.work.caddy"
    old_record = (tmp_path / "state" / "browser_access.json").read_bytes()
    new_root = _root(tmp_path, "moved-caddy")
    config.browser_access = {
        "domain": "example.com",
        "port": 443,
        "caddy_directory": str(new_root),
    }
    config.paperclip = replace(
        config.paperclip, public_url="https://paperclip-work.example.com"
    )

    def fail_record(_config):
        raise OSError("disk full")

    monkeypatch.setattr(browser, "write_record", fail_record)
    with pytest.raises(OSError, match="disk full"):
        browser.apply_live(config, lambda: None)
    assert old_fragment.is_file()
    assert not (new_root / "sites" / "campo-host.work.caddy").exists()
    assert (tmp_path / "state" / "browser_access.json").read_bytes() == old_record


def test_caddy_directory_move_reload_failure_restores_old_and_removes_new(
    tmp_path, route_env, monkeypatch
):
    config = _config(tmp_path, route_env)
    _register(config)
    old_fragment = route_env / "sites" / "campo-host.work.caddy"
    old_contents = old_fragment.read_bytes()
    record = tmp_path / "state" / "browser_access.json"
    old_record = record.read_bytes()
    new_root = _root(tmp_path, "moved-reload-caddy")
    config.browser_access = {
        "domain": "example.com",
        "port": 443,
        "caddy_directory": str(new_root),
    }
    calls = 0

    def fail_second_reload(*args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise subprocess.CalledProcessError(1, ["caddy"])

    monkeypatch.setattr(
        "control_plane.common.browser_access.subprocess.run", fail_second_reload
    )
    with pytest.raises(RuntimeError, match=r"loopback.*rerun"):
        browser.apply_live(config, lambda: None)
    assert old_fragment.read_bytes() == old_contents
    assert not (new_root / "sites" / "campo-host.work.caddy").exists()
    assert record.read_bytes() == old_record


def test_compose_failure_restores_withdrawn_route(tmp_path, route_env):
    config = _config(tmp_path, route_env)
    _register(config)
    fragment = route_env / "sites" / "campo-host.work.caddy"
    before = fragment.read_bytes()
    config.paperclip = replace(config.paperclip, browser_access=False)
    config.browser_access = None

    def fail_apply():
        raise RuntimeError("compose failed")

    with pytest.raises(RuntimeError, match="compose failed"):
        browser.apply_live(config, fail_apply)
    assert fragment.read_bytes() == before
    assert (tmp_path / "state" / "browser_access.json").is_file()


def test_render_only_does_not_call_browser_preflight_or_apply(
    tmp_path, monkeypatch, capsys
):
    config = _config(tmp_path, _root(tmp_path))
    config.hermes = SimpleNamespace(profiles=[])
    monkeypatch.setattr(cli, "load", lambda *_args, **_kwargs: config)
    monkeypatch.setattr(cli, "agent_warnings", lambda _config: [])
    monkeypatch.setattr(cli, "render_all", lambda _config: {"rendered": True})
    monkeypatch.setattr(
        "control_plane.host.cli.browser.preflight",
        lambda _config: pytest.fail("render-only called browser preflight"),
    )
    monkeypatch.setattr(
        "control_plane.host.cli.browser.apply_live",
        lambda *_args: pytest.fail("render-only called browser apply"),
    )
    cli.main(["apply", "--render-only", str(tmp_path / "host.yml")])
    assert json.loads(capsys.readouterr().out) == {"rendered": True}


def test_doctor_reports_registered_route_when_paperclip_is_down(
    tmp_path, route_env, monkeypatch
):
    config = _config(tmp_path, route_env)
    browser.write_record(config)
    fragment = route_env / "sites" / "campo-host.work.caddy"
    fragment.write_text("# Campo connected host\n")
    monkeypatch.setattr(
        browser, "paperclip_health", lambda *_args, **_kwargs: (False, "down")
    )
    result = browser.doctor(config)
    assert len(result) == 1
    assert result[0].ok is False
    assert "Paperclip is down" in result[0].detail
