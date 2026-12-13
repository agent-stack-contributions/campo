"""Exercise sandbox model transport, credentials and endpoint checks."""

import json
import stat
import subprocess
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from typing import Any

import pytest

from control_plane.sandbox import cache, cli, install, instance, services, staffing
from control_plane.sandbox.release import PACKAGE_DIR


def test_model_route_is_opt_in_and_survives_import(guest, monkeypatch):
    install.PRIVATE.mkdir()
    directory = install.ROOT / "control_plane/sandbox"
    directory.mkdir(parents=True)
    for name in ("isolation.nft", "offline.nft", "internet.nft"):
        (directory / name).write_bytes(
            (cli.REPO / "control_plane/sandbox" / name).read_bytes()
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
    install.guarded_network(policy=install.OFFLINE)
    assert "192.168.5.2" not in installed[-1]
    (install.PRIVATE / "model.json").write_text('{"name":"local","port":11434}')
    for policy in (install.SETUP, install.OFFLINE):
        install.guarded_network(policy=policy)
        output, forward = installed[-1].split("chain forward {", 1)
        assert "192.168.5.2" not in output
        assert (
            'iifname { "campo-model", "campo-team" } oifname @uplinks ip daddr 192.168.5.2 tcp dport 11434 return'
            in forward
        )
        assert (
            'iifname { "campo-model", "campo-team" } oifname @uplinks counter reject'
            in forward
        )


def test_hermes_probes_model_from_worker_container(monkeypatch):
    from control_plane.sandbox import health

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
    from control_plane.sandbox import health

    class ModelEndpoint(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.headers.get("Authorization") != "Bearer fixture-key":
                self.send_error(401)
                return
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"data":[{"id":"selected-model"}]}')

    run = subprocess.run

    def run_probe(args, **kwargs):
        assert args[:3] == ["docker", "exec", "-i"]
        assert kwargs["input"] == "fixture-key\n"
        return run([sys.executable, *args[args.index("-c") :]], **kwargs)

    monkeypatch.setattr(health, "MODEL_HOST", "127.0.0.1")
    monkeypatch.setattr(health, "container", lambda *_: "worker")
    monkeypatch.setattr(subprocess, "run", run_probe)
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
        install.main({}, {"name": "local", "port": 11434}, image="unused")
    install.main({}, image="unused")


def hermes_guest(guest, monkeypatch, *, fresh=True):
    """Prepare the fake guest bits hermes_config reads; returns the guest tmp path."""
    policy = install.ROOT / "components" / "agent-runtime" / "hermes" / "hire"
    policy.mkdir(parents=True)
    (policy / "policy.example.json").write_bytes(
        (
            cli.REPO / "components/agent-runtime/hermes/hire/policy.example.json"
        ).read_bytes()
    )
    if fresh:
        install.PRIVATE.mkdir()
    monkeypatch.setattr(install, "token", lambda _name: "synthetic")
    return guest


def hermes_configuration(model, api_key=None):
    inventory = install.config({"paperclip": 3100, "zulip": 8443, "forgejo": 3300})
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


def test_lead_instructions_end_with_the_writing_rule(guest, monkeypatch):
    hermes_guest(guest, monkeypatch)
    lead = install.ROOT / PACKAGE_DIR / "team-lead.md"
    lead.parent.mkdir(parents=True, exist_ok=True)
    lead.write_bytes((cli.REPO / PACKAGE_DIR / "team-lead.md").read_bytes())
    inventory = install.config({"paperclip": 3100, "zulip": 8443, "forgejo": 3300})
    install.hermes_config(
        inventory,
        3100,
        services.Agent(
            paperclip=services.Api("http://127.0.0.1"),
            company="company",
            agent="agent",
            bridge_key="bridge-key",
            bot={"email": "bot@t", "api_key": "bot-key", "owner_email": "owner@t"},
            lead_key="lead-key",
        ),
        {"name": "local", "port": 11434},
    )
    role = inventory["stack_components"]["hermes"]["roles"][0]
    assert role["instructions"].startswith("You lead the Sandbox project.")
    assert role["instructions"].endswith(staffing.DEFAULT_RULES)
    # The lead stops patching a workaround after its second fix (CAM-363).
    assert "second fix within a week" in " ".join(role["instructions"].split())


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
    rendered = json.dumps(settings) + json.dumps(_inventory)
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
    cli = cache.PREPARED / "paperclip-cli"
    for path in (
        cli / "node_modules/.bin/paperclipai",
        cli / "skills/paperclip/SKILL.md",
    ):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
    hermes_guest(guest, monkeypatch, fresh=False)
    monkeypatch.setattr(install, "run", lambda *args, **kwargs: "")
    monkeypatch.setattr(install, "stage_prepared_sources", lambda _inventory: None)
    written: dict[str, Any] = {}
    monkeypatch.setattr(
        install, "play", lambda inventory: written.setdefault("inventory", inventory)
    )
    monkeypatch.setattr(cache, "manifests", lambda: ({"paperclip": {}}, "fixture"))
    monkeypatch.setattr(cache, "paperclip_runtime", lambda **_kw: "sha256:" + "a" * 64)
    monkeypatch.setattr(install, "prepare_guest", lambda **_kwargs: None)
    overlay = install.PRIVATE / "paperclip.compose.json"

    def prepare_files():
        (install.PRIVATE / "paperclip.env").touch()
        overlay.write_text(
            json.dumps(
                {
                    "services": {
                        "server": {"environment": {}},
                        "hermes-dispatch": {"networks": {}},
                    }
                }
            )
        )

    monkeypatch.setattr(install, "prepare_files", prepare_files)
    monkeypatch.setattr(install, "prepare_dispatch", lambda **_kwargs: None)
    monkeypatch.setattr(cache, "managed_hermes", lambda **_kwargs: "sha256:" + "b" * 64)
    monkeypatch.setattr(cache, "standing_hermes", lambda *, cached: "unused")
    paperclip = services.Api("http://127.0.0.1")
    monkeypatch.setattr(
        paperclip, "call", lambda _route: [{"id": "project", "name": "Sandbox"}]
    )

    monkeypatch.setattr(install, "guarded_network", lambda **_kwargs: None)
    monkeypatch.setattr(
        install,
        "owner_setup",
        lambda *_args, **_kwargs: services.Agent(
            paperclip=paperclip,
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
    image = install.admit({"instance_id": "new-instance", "prepared": True})
    install.main(
        {"paperclip": 1, "zulip": 2, "forgejo": 3},
        model,
        "endpoint-secret",
        image=image,
    )
    assert (install.PRIVATE / "model-key").read_text() == "endpoint-secret\n"
    assert stat.S_IMODE((install.PRIVATE / "model-key").stat().st_mode) == 0o600
    assert "endpoint-secret" not in (install.PRIVATE / "model.json").read_text()
    assert "endpoint-secret" not in json.dumps(written["inventory"])
    assert "endpoint-secret" not in overlay.read_text()
    assert (
        install.PRIVATE / "team/model.env"
    ).read_text() == "CAMPO_MODEL_API_KEY=endpoint-secret\n"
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
    install.main({}, {"name": "gpt-5", "port": 4000}, image="unused")
    assert seen == ["stored-secret"]
    with pytest.raises(RuntimeError, match="Use a new sandbox name"):
        install.main(
            {}, {"name": "gpt-5", "port": 4000}, "replacement-key", image="unused"
        )


@pytest.mark.parametrize("saved_file_exists", [True, False])
def test_up_uses_the_guest_key_after_removing_the_host_key(
    guest, monkeypatch, saved_file_exists
):
    (cache.PREPARED / "manifest.json").write_text(
        json.dumps({"inputs": "current", "hermes_image": "unused"})
    )
    install.PRIVATE.mkdir()
    (guest / "instance-id").write_text("new-instance")
    (install.PRIVATE / "installed").touch()
    saved_key = install.PRIVATE / "model-key"
    if saved_file_exists:
        saved_key.write_text("stored-secret\n")
    else:
        (install.PRIVATE / "hermes.env").write_text(
            f"{install.MODEL_KEY_ENV}=stored-secret\n"
        )

    lab = cli.Sandbox("limactl", guest, "campo-test")
    lab.state.write_text(
        json.dumps(
            {
                "revision": "a" * 40,
                "ports": {},
                "instance_id": "new-instance",
                "source": "/fixture/source",
                "model": {
                    "name": "selected-model",
                    "port": 4000,
                    "transport": "responses",
                    "api_key_file": str(guest / "removed.key"),
                },
            }
        )
    )
    monkeypatch.setattr(instance, "command", lambda *args, **kwargs: b"archive")
    monkeypatch.setattr(lab, "instance_status", lambda: "Stopped")
    monkeypatch.setattr(lab, "run", lambda *args, **kwargs: b"")
    monkeypatch.setattr(lab, "check_ready", lambda _config: None)
    monkeypatch.setattr(lab, "urls", lambda: None)
    from control_plane.sandbox import guest as guest_ops

    probes = []
    monkeypatch.setattr(
        guest_ops, "check_hermes_model", lambda *args: probes.append(args)
    )

    def call_guest(*args, capture=False, data=None):
        assert not capture
        if args[:4] == ("python3", "-u", "-", "resume"):
            return b""
        request = json.loads(data)
        assert args[-1] == "resume"
        assert request["api_key"] is None
        assert "api_key_file" not in request["model"]
        guest_ops.main("resume", request)

    monkeypatch.setattr(lab, "guest", call_guest)
    lab.up()
    assert probes == [("campo-agent", "selected-model", 4000, "stored-secret")]
    assert saved_key.read_text() == "stored-secret\n"
    if not saved_file_exists:
        assert stat.S_IMODE(saved_key.stat().st_mode) == 0o600


def test_health_reports_endpoint_authentication(monkeypatch):
    from control_plane.sandbox import health

    def reject(*_args, **_kwargs):
        raise services.ApiError("/v1/models", 401)

    monkeypatch.setattr(health, "read_endpoint", reject)
    with pytest.raises(RuntimeError, match="requires authentication"):
        health.check_host_model("gpt-5", 4000)
    with pytest.raises(RuntimeError, match="api_key_file"):
        health.check_host_model("gpt-5", 4000, "endpoint-secret")


def test_endpoint_key_file_errors_are_actionable(tmp_path):
    from control_plane.sandbox import health

    assert health.endpoint_key({}) is None
    with pytest.raises(RuntimeError, match="api_key_file"):
        health.endpoint_key({"api_key_file": str(tmp_path / "absent")})
    empty = tmp_path / "empty.key"
    empty.write_text("  \n")
    empty.chmod(0o600)
    with pytest.raises(RuntimeError, match="empty"):
        health.endpoint_key({"api_key_file": str(empty)})
    filled = tmp_path / "filled.key"
    filled.write_text("secret\n")
    filled.chmod(0o600)
    assert health.endpoint_key({"api_key_file": str(filled)}) == "secret"
