"""Exercise sandbox startup and cache admission without starting a VM."""

import argparse
import json
import socket
import ssl
import time

import pytest
import yaml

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


def test_prints_guest_credentials_without_capturing_stdout(tmp_path, capfd):
    lima = tmp_path / "limactl"
    lima.write_text(
        "#!/bin/sh\nset -eu\n"
        'test "$1" = shell && test "$4" = cat\n'
        "printf '%s\\n' 'Paperclip: sample sign-in' 'Zulip: sample sign-in' "
        "'Forgejo: sample sign-in'\n"
    )
    lima.chmod(0o700)
    lab = cli.Sandbox(str(lima), tmp_path, "campo-test")
    lab.state.touch()

    cli.dispatch(lab, argparse.Namespace(action="credentials", name="test"))

    assert capfd.readouterr().out.splitlines() == [
        "Paperclip: sample sign-in",
        "Zulip: sample sign-in",
        "Forgejo: sample sign-in",
    ]


def test_cold_lima_config_has_the_guest_marker_and_probe():
    config = yaml.safe_load(cli.lima_config({"paperclip": 34567}))
    assert any("/etc/campo-sandbox" in row["script"] for row in config["provision"])
    assert "docker info" in config["probes"][0]["script"]
    assert config["portForwards"][0]["hostIP"] == "127.0.0.1"


def test_refuses_a_base_template_without_probes(tmp_path, monkeypatch):
    template = tmp_path / "qualification/ci/ubuntu-24.04.yaml"
    template.parent.mkdir(parents=True)
    template.write_text("provision: []\n")
    monkeypatch.setattr(cli, "REPO", tmp_path)

    with pytest.raises(RuntimeError, match="missing its probes section"):
        cli.lima_config({})


def test_prepared_lima_config_keeps_the_digest_and_native_probe(tmp_path):
    image = tmp_path / "campo-base.qcow2"
    digest = "a" * 64
    image.touch()
    image.with_suffix(".qcow2.sha256").write_text(f"{digest}  {image.name}\n")

    rendered = cli.lima_config({"paperclip": 34567}, image)
    config = yaml.safe_load(rendered)

    assert rendered.count("\nimages:") == rendered.count("\nprobes:") == 1
    assert config["images"] == [
        {"location": image.as_uri(), "arch": "x86_64", "digest": f"sha256:{digest}"}
    ]
    assert "docker info" in config["probes"][0]["script"]
    assert "provision" not in config
    assert config["mounts"] == []


def test_refuses_a_prepared_template_without_images(tmp_path, monkeypatch):
    template = tmp_path / "qualification/ci/ubuntu-24.04.yaml"
    template.parent.mkdir(parents=True)
    template.write_text("vmType: qemu\nprobes:\n  - script: test\n")
    monkeypatch.setattr(cli, "REPO", tmp_path)

    with pytest.raises(RuntimeError, match="missing its images section"):
        cli.lima_config({}, tmp_path / "campo-base.qcow2")


def test_stopped_sandbox_refuses_an_occupied_port(tmp_path, monkeypatch):
    lab = cli.Sandbox("limactl", tmp_path, "campo-test")
    monkeypatch.setattr(lab, "instance_status", lambda: "Stopped")
    monkeypatch.setattr(lab, "run", lambda *args: pytest.fail("VM must remain stopped"))
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        port = listener.getsockname()[1]
        lab.state.write_text(json.dumps({"ports": {"zulip": port}}))
        with pytest.raises(
            RuntimeError, match=rf"zulip host port 127\.0\.0\.1:{port} is in use"
        ):
            lab.up()


def test_lima_reports_conflict_after_initial_port_check(tmp_path):
    lab = cli.Sandbox("limactl", tmp_path, "campo-test")
    log = tmp_path / "vm" / "campo-test" / "ha.stderr.log"
    log.parent.mkdir(parents=True)
    log.write_text(
        '"error":"listen tcp 127.0.0.1:34567: bind: address already in use"\n'
    )

    with pytest.raises(
        RuntimeError, match=r"zulip host port 127\.0\.0\.1:34567 is in use"
    ):
        lab.check_forwarding_conflicts({"zulip": 34567})


def test_old_lima_conflict_does_not_block_resume(tmp_path, monkeypatch):
    lab = cli.Sandbox("limactl", tmp_path, "campo-test")
    lab.state.write_text(json.dumps({"ports": {"zulip": 34567}}))
    lab.forwarding_log.parent.mkdir(parents=True)
    lab.forwarding_log.write_text("127.0.0.1:34567: address already in use\n")
    monkeypatch.setattr(lab, "instance_status", lambda: "Stopped")
    monkeypatch.setattr(cli, "require_free_ports", lambda _ports: None)
    monkeypatch.setattr(lab, "run", lambda *args: b"")
    monkeypatch.setattr(lab, "install", lambda: None)
    monkeypatch.setattr(lab, "check_ready", lambda: None)
    announced = []
    monkeypatch.setattr(lab, "urls", lambda: announced.append(True))

    lab.up()

    assert announced == [True]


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


def test_readiness_retries_a_premature_tls_close(monkeypatch):
    monkeypatch.setattr(time, "sleep", lambda _seconds: None)
    attempts = iter([ssl.SSLEOFError("listener still starting"), {"status": "ok"}])

    def read():
        value = next(attempts)
        if isinstance(value, ssl.SSLEOFError):
            raise value
        return value

    assert services.wait("health", read, bool) == {"status": "ok"}


def test_model_route_is_opt_in_and_survives_import(guest, monkeypatch):
    install.PRIVATE.mkdir()
    (install.ROOT / "sandbox").mkdir()
    for name in ("isolation.nft", "offline.nft"):
        (install.ROOT / "sandbox" / name).write_bytes(
            (cli.REPO / "sandbox" / name).read_bytes()
        )
    installed = []

    def run(*args, data=None, **_kwargs):
        if args[:3] == ("ip", "-4", "-json"):
            return '[{"dev":"eth0"}]'
        if args[:3] == ("ip", "-6", "-json"):
            return "[]"
        if args == ("sudo", "tee", "/etc/nftables.conf"):
            installed.append(data)
        return ""

    monkeypatch.setattr(install, "run", run)
    install.guarded_network(offline=True)
    assert "192.168.5.2" not in installed[-1]
    (install.PRIVATE / "model.json").write_text('{"name":"local","port":11434}')
    for offline in (False, True):
        install.guarded_network(offline=offline)
        output, forward = installed[-1].split("chain forward {", 1)
        assert "192.168.5.2" not in output
        assert (
            'iifname "campo-model" oifname @uplinks ip daddr 192.168.5.2 tcp dport 11434 return'
            in forward
        )
        assert 'iifname "campo-model" oifname @uplinks counter reject' in forward


def test_default_setup_provisions_no_agent_or_work(guest, monkeypatch):
    (cache.PREPARED / "manifest.json").write_text(
        json.dumps({"inputs": "current", "hermes_image": "unused"})
    )
    monkeypatch.setattr(install, "run", lambda *args, **kwargs: "")
    monkeypatch.setattr(install, "stage_prepared_sources", lambda _inventory: None)
    monkeypatch.setattr(install, "prepare_guest", lambda **kwargs: None)
    deployed: list[dict[str, dict[str, object]]] = []
    monkeypatch.setattr(install, "play", deployed.append)
    owner_options = []

    def setup(*_args, with_agent):
        owner_options.append(with_agent)

    monkeypatch.setattr(install, "owner_setup", setup)
    install.main({"paperclip": 1234, "forgejo": 2345, "zulip": 3456})
    assert (install.PRIVATE / "installed").is_file()
    assert not (install.PRIVATE / "model.json").exists()
    assert not (install.PRIVATE / "hermes.env").exists()
    assert owner_options == [False]
    assert set(deployed[0]["stack_components"]) == {"paperclip", "forgejo", "zulip"}
    assert set(
        json.loads((install.PRIVATE / "paperclip.compose.json").read_text())["services"]
    ) == {"db", "server"}


def test_hermes_probes_model_from_worker_container(monkeypatch):
    from sandbox import health

    calls: list[tuple[str, ...]] = []

    def docker(*args):
        calls.append(args)
        return '{"data": [{"id": "selected-model"}]}'

    monkeypatch.setattr(health, "container", lambda *_: "profile-container")
    monkeypatch.setattr(health, "docker", docker)
    health.check_hermes_model("campo-agent", "selected-model", 11434)
    assert calls[0][:5] == (
        "exec",
        "--user",
        "1000:1000",
        "profile-container",
        "/opt/hermes/.venv/bin/python",
    )
    assert calls[0][-2:] == ("192.168.5.2", "11434")
    with pytest.raises(RuntimeError, match="does not list missing-model"):
        health.check_hermes_model("campo-agent", "missing-model", 11434)


def test_resume_keeps_model_check_visible(guest, monkeypatch):
    (cache.PREPARED / "manifest.json").write_text(
        json.dumps({"inputs": "current", "hermes_image": "unused"})
    )
    install.PRIVATE.mkdir()
    (guest / "instance-id").write_text("new-instance")
    (install.PRIVATE / "installed").touch()

    def unavailable(profile, name, port):
        assert (profile, name, port) == ("campo-agent", "local", 11434)
        raise RuntimeError("Hermes cannot read /v1/models")

    monkeypatch.setattr(install, "check_hermes_model", unavailable)
    with pytest.raises(RuntimeError, match="Hermes cannot read"):
        install.main({}, {"name": "local", "port": 11434})
    install.main({})
