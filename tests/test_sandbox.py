"""Exercise sandbox startup and cache admission without starting a VM."""

import argparse
import json
import os
import shutil
import socket
import ssl
import subprocess
import sys
import time
import venv
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from unittest.mock import Mock

import pytest
from ruamel.yaml import YAML

from sandbox import cache, cli, health, install, services


def test_launcher_uses_checkout_venv_without_activation(tmp_path):
    checkout = tmp_path / "example checkout"
    package = checkout / "sandbox"
    package.mkdir(parents=True)
    shutil.copyfile(cli.REPO / "campo", checkout / "campo")
    (package / "cli.py").write_text(
        "import json, os, sys\n"
        "def main():\n"
        "    print(json.dumps([sys.prefix, os.getcwd(), sys.argv[1:]]))\n"
    )
    environment = checkout / ".venv"
    venv.EnvBuilder(symlinks=True).create(environment)
    finished = subprocess.run(  # noqa: S603 -- Python runs the fixture launcher
        [sys.executable, str(checkout / "campo"), "sandbox", "status", "dev"],
        cwd=tmp_path,
        capture_output=True,
        check=True,
        text=True,
        timeout=10,
    )
    prefix, cwd, arguments = json.loads(finished.stdout)
    assert Path(prefix).resolve() == environment.resolve()
    assert Path(cwd).resolve() == tmp_path.resolve()
    assert arguments == ["sandbox", "status", "dev"]


@pytest.mark.parametrize(("compose_version", "expected"), [("5.8.0", 0), ("", 42)])
def test_lima_bootstrap_skips_downloads_with_pinned_runtime(
    compose_version, expected, tmp_path
):
    template = cli.REPO / "qualification/ci/ubuntu-24.04.yaml"
    script = YAML(typ="safe").load(template)["provision"][0]["script"]
    commands = {
        "docker": (
            'if [ "$1" = --version ]; then echo "Docker version 29.10.0, build fixture"; '
            'else echo "$FIXTURE_COMPOSE_VERSION"; fi'
        ),
        "id": "echo 'campo docker'",
        "systemctl": "exit 0",
        "apt-get": "exit 42",
    }
    for name, body in commands.items():
        executable = tmp_path / name
        executable.write_text(f"#!/bin/sh\n{body}\n")
        executable.chmod(0o700)
    result = subprocess.run(  # noqa: S603 -- repository provision script with fixture tools
        ["bash", "-c", script.replace("{{.User}}", "campo")],  # noqa: S607
        env=dict(
            os.environ,
            PATH=f"{tmp_path}{os.pathsep}{os.defpath}",
            FIXTURE_COMPOSE_VERSION=compose_version,
        ),
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == expected, result.stderr


def test_status_finds_existing_vm_through_linked_xdg_registry(tmp_path):
    xdg_state = tmp_path / "xdg"
    xdg_state.mkdir()
    existing = tmp_path / "existing-campo"
    vm = existing / "vm"
    vm.mkdir(parents=True)
    (xdg_state / "campo").symlink_to(existing, target_is_directory=True)
    (existing / "campo-dev.json").write_text(json.dumps({"revision": "a" * 40}))
    (vm / "instances.jsonl").write_text('{"name": "campo-dev", "status": "Stopped"}\n')

    lima = tmp_path / "limactl"
    lima.write_text(
        "#!/bin/sh\n"
        'test "$*" = "list --json" || exit 1\n'
        'printf "%s\\n" "$LIMA_HOME" > "$LIMA_HOME_READBACK"\n'
        'cat "$LIMA_HOME/instances.jsonl"\n'
    )
    lima.chmod(0o700)
    readback = tmp_path / "lima-home"
    finished = subprocess.run(  # noqa: S603 -- Python runs Campo with a fixture limactl
        [sys.executable, str(cli.REPO / "campo"), "sandbox", "status", "dev"],
        env=dict(
            os.environ,
            PATH=f"{tmp_path}{os.pathsep}{os.defpath}",
            XDG_STATE_HOME=str(xdg_state),
            LIMA_HOME_READBACK=str(readback),
        ),
        capture_output=True,
        check=True,
        text=True,
        timeout=10,
    )
    assert Path(readback.read_text().strip()) == vm.resolve()
    assert "campo-dev: Stopped" in finished.stdout
    assert f"Last applied revision: {'a' * 40}" in finished.stdout


@pytest.mark.parametrize(
    "scenario",
    [
        (
            [
                "campo-dev.json",
                "campo-dev.pending.json",
                "campo-archive.json",
                "campo-setup.pending.json",
                "unrelated.json",
            ],
            "/fixture/limactl",
            [
                "archive: Stopped",
                "dev: Running (unfinished apply)",
                "setup: VM not created (unfinished apply)",
            ],
        ),
        (["campo-dev.json"], None, ["dev: VM status unavailable"]),
        ([], "/fixture/limactl", ["No sandboxes found."]),
    ],
    ids=["saved-sandboxes", "no-lima", "empty-registry"],
)
def test_sandbox_list(scenario, tmp_path, monkeypatch, capsys):
    records, lima, expected = scenario
    registry = tmp_path / "campo"
    registry.mkdir()
    for name in records:
        (registry / name).write_text("{}")
    read_lima = Mock(
        return_value=(
            b'{"name":"campo-dev","status":"Running"}\n'
            b'{"name":"campo-archive","status":"Stopped"}\n'
            b'{"name":"campo-unregistered","status":"Running"}\n'
        )
    )
    monkeypatch.setattr(cli, "command", read_lima)
    monkeypatch.setattr(shutil, "which", lambda _: lima)
    monkeypatch.setattr(sys, "argv", ["campo", "sandbox", "list"])
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    monkeypatch.setenv("LIMA_HOME", "/fixture/ignored")

    cli.main()

    assert capsys.readouterr().out.splitlines() == expected
    assert os.environ["LIMA_HOME"] == str(registry.resolve() / "vm")
    assert sorted(path.name for path in registry.iterdir()) == sorted(records)
    if records and lima:
        read_lima.assert_called_once_with([lima, "list", "--json"], capture=True)
    else:
        read_lima.assert_not_called()


def test_starter_agent_has_one_hour_for_a_run(tmp_path, monkeypatch):
    config = {}

    def capture_agent(_api, _route, name, fields):
        if name == services.BOT_NAME:
            config.update(fields["adapterConfig"])
        return {"id": "fixture"}

    monkeypatch.setattr(services, "find_or_create", capture_agent)
    (tmp_path / "paperclip-reporting-key").write_text("fixture")
    services.enroll_agent(
        services.Api("http://127.0.0.1"), "company", "project", tmp_path, "fixture"
    )

    assert config["timeoutSec"] == 3600


@pytest.mark.parametrize("cached", [False, True])
def test_paperclip_runtime_uses_the_cumulative_image(cached, monkeypatch):
    expected = "sha256:" + "a" * 64
    calls = []
    monkeypatch.setattr(cache, "run", lambda *args: calls.append(args))
    inspect_image = Mock(return_value=expected)
    monkeypatch.setattr(cache, "image_id", inspect_image)
    assert (
        cache.paperclip_runtime({"sandbox_image_id": expected}, cached=cached)
        == expected
    )
    inspect_image.assert_called_once_with(cache.PAPERCLIP_RUNTIME_TAG)
    assert calls == (
        []
        if cached
        else [
            (
                "recipes/runtime-images/build.sh",
                "paperclip",
                "reporting-line",
                cache.PAPERCLIP_RUNTIME_TAG,
            )
        ]
    )


def test_paperclip_runtime_rejects_an_unexpected_cached_image(monkeypatch):
    monkeypatch.setattr(cache, "image_id", lambda _tag: "sha256:" + "b" * 64)
    with pytest.raises(RuntimeError, match="the sandbox pin"):
        cache.paperclip_runtime({"sandbox_image_id": "sha256:" + "a" * 64}, cached=True)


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
    lab.state.write_text(
        json.dumps({"ports": {"paperclip": 3100, "zulip": 4200, "forgejo": 5300}})
    )

    cli.dispatch(lab, argparse.Namespace(action="credentials", name="test"))

    assert capfd.readouterr().out.splitlines() == [
        "Paperclip     http://127.0.0.1:3100",
        "Zulip         https://chat.campo.localhost:4200",
        "Forgejo       http://127.0.0.1:5300",
        "",
        "Sign-in credentials",
        "Paperclip: sample sign-in",
        "Zulip: sample sign-in",
        "Forgejo: sample sign-in",
    ]


def test_cold_lima_config_has_the_guest_marker_and_probe():
    config = YAML(typ="safe").load(cli.lima_config({"paperclip": 34567}))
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
    config = YAML(typ="safe").load(rendered)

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


def test_forgejo_readiness_accepts_the_recorded_health_response(monkeypatch):
    # Captured from the private Campo sandbox with no credentials.
    body = (Path(__file__).parent / "fixtures/forgejo-health.json").read_bytes()

    class ForgejoEndpoint(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path != "/api/healthz" or "Authorization" in self.headers:
                self.send_error(403)
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/health+json")
            self.end_headers()
            self.wfile.write(body)

    def bounded_wait(label, read, ready, timeout):
        return services.wait(label, read, ready, timeout=min(timeout, 2))

    monkeypatch.setattr(health, "wait", bounded_wait)
    with ThreadingHTTPServer(("127.0.0.1", 0), ForgejoEndpoint) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            health.wait_endpoint("forgejo", server.server_port, None)
        finally:
            server.shutdown()
            thread.join()


def test_old_lima_conflict_does_not_block_resume(tmp_path, monkeypatch):
    lab = cli.Sandbox("limactl", tmp_path, "campo-test")
    lab.state.write_text(json.dumps({"ports": {"zulip": 34567}}))
    lab.forwarding_log.parent.mkdir(parents=True)
    lab.forwarding_log.write_text("127.0.0.1:34567: address already in use\n")
    monkeypatch.setattr(lab, "instance_status", lambda: "Stopped")
    monkeypatch.setattr(cli, "require_free_ports", lambda _ports: None)
    monkeypatch.setattr(lab, "run", lambda *args: b"")
    monkeypatch.setattr(lab, "check_ready", lambda _config: None)
    announced = []
    monkeypatch.setattr(lab, "urls", lambda: announced.append(True))

    lab.up()

    assert announced == [True]


def test_up_checks_forwarded_services_even_when_vm_is_running(tmp_path, monkeypatch):
    lab = cli.Sandbox("limactl", tmp_path, "campo-test")
    lab.state.write_text(json.dumps({"ports": {"zulip": 34567}}))
    monkeypatch.setattr(lab, "instance_status", lambda: "Running")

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


def test_default_setup_provisions_no_agent_or_work(guest, monkeypatch):
    (cache.PREPARED / "manifest.json").write_text(
        json.dumps({"inputs": "current", "hermes_image": "unused"})
    )
    monkeypatch.setattr(install, "run", lambda *args, **kwargs: "")
    monkeypatch.setattr(install, "stage_prepared_sources", lambda _inventory: None)
    monkeypatch.setattr(cache, "manifests", lambda: ({"paperclip": {}}, "fixture"))
    monkeypatch.setattr(
        cache, "paperclip_runtime", lambda _spec, **_kw: "sha256:" + "a" * 64
    )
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
    paperclip = deployed[0]["stack_components"]["paperclip"]
    assert isinstance(paperclip, dict)
    assert paperclip["runtime_image"] == "sha256:" + "a" * 64
    assert set(deployed[0]["stack_components"]) == {"paperclip", "forgejo", "zulip"}
    assert set(
        json.loads((install.PRIVATE / "paperclip.compose.json").read_text())["services"]
    ) == {"db", "server"}
