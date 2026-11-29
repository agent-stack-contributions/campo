"""Exercise sandbox startup and cache admission without starting a VM."""

import argparse
import json
import socket
import ssl
import stat
import subprocess
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from typing import Any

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


def test_authenticated_hermes_probe_sends_the_endpoint_bearer(monkeypatch):
    from sandbox import health

    class ModelEndpoint(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.headers.get("Authorization") != "Bearer fixture-key":
                self.send_error(401)
                return
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"data":[{"id":"selected-model"}]}')

    def run_probe(*args, data=None):
        return subprocess.check_output(  # noqa: S603 -- run our fixed probe directly
            [sys.executable, *args[args.index("-c") :]],
            input=data,
            text=True,
            timeout=5,
        )

    monkeypatch.setattr(health, "MODEL_HOST", "127.0.0.1")
    monkeypatch.setattr(health, "container", lambda *_: "worker")
    monkeypatch.setattr(health, "docker", run_probe)
    with ThreadingHTTPServer(("127.0.0.1", 0), ModelEndpoint) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            health.check_hermes_model(
                "campo-agent", "selected-model", server.server_port, "fixture-key"
            )
        finally:
            server.shutdown()
            thread.join()


def test_resume_keeps_model_check_visible(guest, monkeypatch):
    (cache.PREPARED / "manifest.json").write_text(
        json.dumps({"inputs": "current", "hermes_image": "unused"})
    )
    install.PRIVATE.mkdir()
    (guest / "instance-id").write_text("new-instance")
    (install.PRIVATE / "installed").touch()

    def unavailable(profile, name, port, api_key=None):
        assert (profile, name, port) == ("campo-agent", "local", 11434)
        raise RuntimeError("Hermes cannot read /v1/models")

    monkeypatch.setattr(install, "check_hermes_model", unavailable)
    with pytest.raises(RuntimeError, match="Hermes cannot read"):
        install.main({}, {"name": "local", "port": 11434})
    install.main({})


def hermes_guest(guest, monkeypatch, *, fresh=True):
    """Prepare the fake guest bits hermes_config reads; returns the guest tmp path."""
    policy = install.ROOT / "examples" / "native-hermes-hire"
    policy.mkdir(parents=True)
    (policy / "policy.example.json").write_bytes(
        (cli.REPO / "examples/native-hermes-hire/policy.example.json").read_bytes()
    )
    if fresh:
        install.PRIVATE.mkdir()
    monkeypatch.setattr(install, "token", lambda _name: "synthetic")
    return guest


def hermes_configuration(model, api_key=None):
    inventory: dict[str, Any] = {"stack_components": {}, "stack_sensitive": {}}
    install.hermes_config(
        inventory,
        3100,
        services.Agent(
            paperclip=services.Api("http://127.0.0.1"),
            company="company",
            agent="agent",
            bridge_key="bridge-key",
            bot={"email": "bot@t", "api_key": "bot-key", "owner_email": "owner@t"},
        ),
        model,
        api_key,
    )
    return inventory, inventory["stack_components"]["hermes"]["roles"][0][
        "configuration"
    ]


def test_responses_transport_uses_named_codex_provider(guest, monkeypatch):
    hermes_guest(guest, monkeypatch)
    _inventory, settings = hermes_configuration(
        {"name": "gpt-5", "port": 4000, "transport": "responses"}, "endpoint-secret"
    )
    gateway = settings["providers"]["campo-gateway"]
    assert gateway["api_mode"] == "codex_responses"
    assert gateway["api"] == "http://192.168.5.2:4000/v1"
    assert gateway["key_env"] == "CAMPO_MODEL_API_KEY"
    assert settings["model"]["provider"] == "campo-gateway"
    assert settings["model"]["default"] == "gpt-5"
    # The bearer lives only in the profile's private env file.
    assert "endpoint-secret" in (install.PRIVATE / "hermes.env").read_text()
    rendered = yaml.safe_dump(settings) + json.dumps(_inventory)
    assert "endpoint-secret" not in rendered


def test_default_transport_profile_config_stays_on_chat_completions(guest, monkeypatch):
    hermes_guest(guest, monkeypatch)
    _inventory, settings = hermes_configuration({"name": "local", "port": 11434})
    assert "providers" not in settings
    assert settings["model"]["provider"] == "custom"
    assert settings["model"]["base_url"] == "http://192.168.5.2:11434/v1"
    assert "key_env" not in settings["model"]
    assert "CAMPO_MODEL_API_KEY" not in (install.PRIVATE / "hermes.env").read_text()


def test_endpoint_key_never_reaches_state_or_logs(guest, monkeypatch):
    (cache.PREPARED / "manifest.json").write_text(
        json.dumps({"inputs": "current", "hermes_image": "unused"})
    )
    hermes_guest(guest, monkeypatch, fresh=False)
    monkeypatch.setattr(install, "run", lambda *args, **kwargs: "")
    monkeypatch.setattr(install, "stage_prepared_sources", lambda _inventory: None)
    written: dict[str, Any] = {}
    monkeypatch.setattr(
        install, "play", lambda inventory: written.setdefault("inventory", inventory)
    )
    monkeypatch.setattr(install, "prepare_guest", lambda **_kwargs: None)
    monkeypatch.setattr(install, "prepare_files", lambda: None)
    monkeypatch.setattr(install, "prepare_dispatch", lambda **_kwargs: None)
    monkeypatch.setattr(install, "guarded_network", lambda **_kwargs: None)
    monkeypatch.setattr(
        install,
        "owner_setup",
        lambda *_args, **_kwargs: services.Agent(
            paperclip=services.Api("http://127.0.0.1"),
            company="c",
            agent="a",
            bridge_key="bk",
            bot={"email": "bot@t", "api_key": "bot-key", "owner_email": "owner@t"},
        ),
    )
    monkeypatch.setattr(install, "wait", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(install, "activate_agent", lambda *_args: None)
    checked = []
    monkeypatch.setattr(
        install,
        "check_hermes_model",
        lambda *_args, **_kwargs: checked.append(_args),
    )
    monkeypatch.setattr(install, "STATE", guest / "state")
    model = {"name": "gpt-5", "port": 4000, "transport": "responses"}
    install.main({"paperclip": 1, "zulip": 2, "forgejo": 3}, model, "endpoint-secret")
    assert (install.PRIVATE / "model-key").read_text() == "endpoint-secret\n"
    assert stat.S_IMODE((install.PRIVATE / "model-key").stat().st_mode) == 0o600
    assert "endpoint-secret" not in (install.PRIVATE / "model.json").read_text()
    assert "endpoint-secret" not in json.dumps(written["inventory"])
    assert checked == [("campo-agent", "gpt-5", 4000, "endpoint-secret")]


def test_resume_uses_stored_endpoint_key(guest, monkeypatch):
    (cache.PREPARED / "manifest.json").write_text(
        json.dumps({"inputs": "current", "hermes_image": "unused"})
    )
    install.PRIVATE.mkdir()
    (guest / "instance-id").write_text("new-instance")
    (install.PRIVATE / "installed").touch()
    (install.PRIVATE / "model-key").write_text("stored-secret\n")
    seen = []
    monkeypatch.setattr(
        install,
        "check_hermes_model",
        lambda profile, name, port, api_key=None: seen.append(api_key),
    )
    install.main({}, {"name": "gpt-5", "port": 4000})
    assert seen == ["stored-secret"]
    with pytest.raises(RuntimeError, match="Use a new sandbox name"):
        install.main({}, {"name": "gpt-5", "port": 4000}, "replacement-key")


def test_build_model_records_transport_and_key_file(tmp_path):
    key_file = tmp_path / "endpoint.key"
    key_file.write_text("secret\n")
    args = argparse.Namespace(
        model="gpt-5",
        model_port=4000,
        model_transport="responses",
        model_api_key_file=key_file,
    )
    model = cli.build_model(args)
    assert model == {
        "name": "gpt-5",
        "port": 4000,
        "transport": "responses",
        "api_key_file": str(key_file.resolve()),
    }
    default = cli.build_model(
        argparse.Namespace(
            model="local",
            model_port=11434,
            model_transport="chat_completions",
            model_api_key_file=None,
        )
    )
    assert default == {"name": "local", "port": 11434}


def test_health_reports_endpoint_authentication(monkeypatch):
    from sandbox import health

    def reject(*_args, **_kwargs):
        raise services.ApiError("/v1/models", 401)

    monkeypatch.setattr(health, "read_endpoint", reject)
    with pytest.raises(RuntimeError, match="requires authentication"):
        health.check_host_model("gpt-5", 4000)
    with pytest.raises(RuntimeError, match="--model-api-key-file"):
        health.check_host_model("gpt-5", 4000, "endpoint-secret")


def test_endpoint_key_file_errors_are_actionable(tmp_path):
    from sandbox import health

    assert health.endpoint_key({}) is None
    with pytest.raises(RuntimeError, match="model-api-key-file"):
        health.endpoint_key({"api_key_file": str(tmp_path / "absent")})
    empty = tmp_path / "empty.key"
    empty.write_text("  \n")
    with pytest.raises(RuntimeError, match="empty"):
        health.endpoint_key({"api_key_file": str(empty)})
    filled = tmp_path / "filled.key"
    filled.write_text("secret\n")
    assert health.endpoint_key({"api_key_file": str(filled)}) == "secret"
