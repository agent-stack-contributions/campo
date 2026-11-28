"""Exercise sandbox startup and cache admission without starting a VM."""

import json
import time

import pytest

from sandbox import cache, cli, install, services


@pytest.fixture
def guest(tmp_path, monkeypatch):
    root = tmp_path / "source"
    root.mkdir()
    monkeypatch.setattr(install, "ROOT", root)
    monkeypatch.setattr(install, "PRIVATE", tmp_path / "private")
    monkeypatch.setattr(install, "STATE", tmp_path / "stack")
    monkeypatch.setattr(cache, "PREPARED", tmp_path / "prepared")
    monkeypatch.setattr(cache, "input_digest", lambda _source: "current")
    monkeypatch.setattr(install, "require_guest", lambda: None)
    monkeypatch.setenv("CAMPO_REQUIRE_PREPARED", "1")
    monkeypatch.setenv("CAMPO_INSTANCE_ID", "new-instance")
    cache.PREPARED.mkdir()
    return tmp_path


def test_existing_proof_cannot_skip_incompatible_base(guest):
    (cache.PREPARED / "manifest.json").write_text(
        json.dumps({"inputs": "outdated", "hermes_image": "unused"})
    )
    install.PRIVATE.mkdir()
    (install.PRIVATE / "proof.json").write_text("{}")
    with pytest.raises(RuntimeError, match="pinned inputs"):
        install.main({})
    assert not (guest / "instance-id").exists()


def test_new_instance_rejects_old_credentials_and_proof(guest):
    (cache.PREPARED / "manifest.json").write_text(
        json.dumps({"inputs": "current", "hermes_image": "unused"})
    )
    install.PRIVATE.mkdir()
    old_credentials = install.PRIVATE / "credentials.txt"
    old_credentials.write_text("synthetic old credentials")
    (install.PRIVATE / "proof.json").write_text("{}")
    with pytest.raises(RuntimeError, match="already contains a Campo sandbox"):
        install.main({})
    assert old_credentials.read_text() == "synthetic old credentials"
    assert not (guest / "instance-id").exists()


def test_prepared_base_rejects_existing_engine_data(guest, monkeypatch):
    monkeypatch.setattr(install, "run", lambda *args, **kw: "an-old-object")
    with pytest.raises(RuntimeError, match="no containers or service volumes"):
        install.admit_instance("new-instance", prepared=True)
    assert not (guest / "instance-id").exists()


def test_admission_allows_reusing_the_same_instance(guest, monkeypatch):
    monkeypatch.setattr(install, "run", lambda *args, **kw: "")
    install.admit_instance("first", prepared=True)
    install.PRIVATE.mkdir()
    install.admit_instance("first", prepared=True)
    with pytest.raises(RuntimeError, match="already contains a Campo sandbox"):
        install.admit_instance("second", prepared=True)
    assert (guest / "instance-id").read_text() == "first\n"


def test_staged_checkout_preserves_symlinks(guest):
    for name in ("paperclip", "zulip"):
        (cache.PREPARED / name).mkdir()
    source = cache.PREPARED / "paperclip"
    (source / "tracked-link").symlink_to("skill.md")
    (source / "skill.md").write_text("synthetic fixture")
    inventory = {"stack_id": "test", "stack_components": {"paperclip": {}, "zulip": {}}}
    install.stage_prepared_sources(inventory)
    link = guest / "stack/paperclip/upstream/tracked-link"
    assert link.is_symlink()
    assert link.read_text() == "synthetic fixture"


def test_paperclip_and_its_database_restart_after_guest_boot(guest, monkeypatch):
    install.PRIVATE.mkdir()
    (install.PRIVATE / "hermes.pem").touch()
    monkeypatch.setattr(install, "run", lambda *args, **kwargs: "fixture/image")

    install.prepare_dispatch()

    overlay = json.loads((install.PRIVATE / "paperclip.compose.json").read_text())
    for service in ("server", "db"):
        assert overlay["services"][service]["restart"] == "unless-stopped"


def test_up_checks_forwarded_services_even_when_vm_is_running(tmp_path, monkeypatch):
    lab = cli.Sandbox("limactl", tmp_path, "campo-test")
    lab.state.write_text(json.dumps({"ports": {"zulip": 34567}}))
    monkeypatch.setattr(lab, "instance_status", lambda: "Running")
    monkeypatch.setattr(lab, "install", lambda: None)
    monkeypatch.setattr(lab, "guest", lambda *args, **kw: b"synthetic cert")
    urls_printed = []
    monkeypatch.setattr(lab, "urls", lambda: urls_printed.append(True))

    def unavailable(ports, cert):
        assert ports == {"zulip": 34567}
        assert cert == "synthetic cert"
        raise RuntimeError("Host endpoint unavailable")

    monkeypatch.setattr(cli, "check_forwarded", unavailable)
    with pytest.raises(RuntimeError, match="Host endpoint unavailable"):
        lab.up()
    assert not urls_printed


@pytest.mark.parametrize("status", [502, 503, 504])
def test_readiness_retries_transient_http_response(status, monkeypatch):
    monkeypatch.setattr(time, "sleep", lambda _seconds: None)
    responses = iter([services.ApiError("/api/health", status), {"status": "ok"}])

    def read():
        value = next(responses)
        if isinstance(value, services.ApiError):
            raise value
        return value

    assert services.wait("health", read, bool) == {"status": "ok"}


def test_readiness_returns_authentication_error_immediately():
    def read():
        raise services.ApiError("/api/health", 403)

    with pytest.raises(services.ApiError, match="403"):
        services.wait("health", read, bool)
