"""Exercise the apply journal and guest configuration against disposable fixtures."""

import json
from pathlib import Path
from typing import Any

import pytest

from campo_app.sandbox import (
    bundle,
    cli,
    diagnostics,
    install,
    lifecycle,
    settings,
    upgrade,
)
from campo_app.sandbox import guest as guest_ops

OLD = "a" * 40
NEW = "b" * 40


def yaml_file(path, revision, extra=""):
    path.write_text(f'revision: "{revision}"\n{extra}')
    return path


def test_yaml_rejects_inline_credentials_and_duplicate_keys(tmp_path):
    path = tmp_path / "sandbox.yaml"
    yaml_file(path, OLD, "model: {name: local, port: 4000, api_key: synthetic}\n")
    with pytest.raises(ValueError, match="Invalid model mapping") as rejected:
        settings.load(path, default_revision=lambda: OLD)
    assert "synthetic" not in str(rejected.value)
    yaml_file(path, OLD, "vm: {cpus: 3, cpus: 4}\n")
    with pytest.raises(ValueError, match="duplicate"):
        settings.load(path, default_revision=lambda: OLD)
    yaml_file(
        path,
        OLD,
        "model: {name: fixture, port: 4000, transport: responses, api_key_file: endpoint.key}\n",
    )
    config = settings.load(path, default_revision=lambda: OLD)
    assert config["model"]["api_key_file"] == str(tmp_path / "endpoint.key")
    assert config["vm"] == settings.DEFAULT_VM


@pytest.fixture
def lab(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    sandbox = cli.Sandbox("unused-lima", tmp_path, "campo-test")
    for name in (
        "boot",
        "check_ready",
        "validate_revision",
        "stage_source",
        "upload_bundle",
        "urls",
        "resume",
        "shutdown_for_snapshot",
    ):
        monkeypatch.setattr(sandbox, name, lambda *args, **kwargs: None)
    monkeypatch.setattr(sandbox, "instance_status", lambda: "Running")
    return sandbox


@pytest.mark.parametrize("example", ["local-model.yml", "responses.yml"])
def test_quickstart_uses_the_checked_out_commit(example, capsys, lab, monkeypatch):
    monkeypatch.setattr(lab, "checkout_revision", lambda: NEW)
    path = cli.REPO / "examples/sandbox" / example
    lifecycle.review(lab, path)
    assert f'"revision": "{NEW}"' in capsys.readouterr().out
    config = settings.load(path, default_revision=lambda: OLD)
    assert config["revision"] == OLD
    assert config["model"]
    assert config["vm"] == settings.DEFAULT_VM


def test_apply_without_revision_keeps_the_install_target(lab, tmp_path, monkeypatch):
    path = tmp_path / "quickstart.yml"
    path.write_text("vm: {}\n")
    monkeypatch.setattr(lab, "instance_status", lambda: None)
    monkeypatch.setattr(lab, "checkout_revision", lambda: OLD)

    def interrupt(*args, **kwargs):
        raise RuntimeError("interrupted fixture install")

    monkeypatch.setattr(lab, "manage", interrupt)
    with pytest.raises(RuntimeError, match="interrupted fixture install"):
        lifecycle.apply(lab, path)
    monkeypatch.setattr(lab, "checkout_revision", lambda: NEW)
    monkeypatch.setattr(lab, "manage", lambda *args, **kwargs: None)
    lifecycle.apply(lab, path)
    assert lab.read()["revision"] == OLD
    lifecycle.apply(lab, path)
    assert lab.read()["revision"] == OLD
    assert not lab.pending.exists()


@pytest.mark.parametrize("browser", [False, True], ids=["local", "private-https"])
def test_apply_shows_urls_and_next_steps(browser, lab, tmp_path, monkeypatch, capsys):
    settings_yaml = "model: {name: sample, port: 18768}\n"
    if browser:
        settings_yaml += "access: {domain: sandbox.example.com, port: 8443, caddy_directory: caddy}\n"
    path = yaml_file(tmp_path / "work.yml", OLD, settings_yaml)
    monkeypatch.setattr(lab, "instance_status", lambda: None)
    monkeypatch.setattr(lab, "manage", lambda *args, **kwargs: None)
    monkeypatch.setattr(lab, "urls", lambda: cli.Sandbox.urls(lab))
    monkeypatch.setattr(lifecycle, "check_host_model", lambda *args: None)
    monkeypatch.setattr("campo_app.sandbox.access.directory", lambda *args: tmp_path)
    monkeypatch.setattr(lab, "publish_access", lambda *args: None)

    lifecycle.apply(lab, path)

    text = capsys.readouterr().out
    assert "Sandbox test is ready." in text
    if browser:
        assert "https://open-test.sandbox.example.com:8443" in text
        assert "https://paperclip-test.sandbox.example.com:8443" in text
    else:
        assert f"http://127.0.0.1:{lab.read()['ports']['paperclip']}" in text
        assert "set up the Campo host default" in text
    assert "./campo sandbox credentials test" in text
    assert "./campo sandbox repo add test my-app /path/to/checkout --ref HEAD" in text
    assert "assign a task to Campo Agent" in text


def test_host_browser_default_only_applies_to_new_sandboxes(lab, tmp_path, monkeypatch):
    directory = tmp_path / "config/campo"
    directory.mkdir(parents=True)
    host = directory / "host.yml"
    host.write_text(
        "access: {domain: campo.example.test, port: 8443, caddy_directory: browser}\n"
    )
    file = yaml_file(tmp_path / "work.yml", OLD)
    monkeypatch.setattr(lab, "instance_status", lambda: None)
    monkeypatch.setattr(lab, "manage", lambda *args, **kwargs: None)
    monkeypatch.setattr(lab, "publish_access", lambda *args: None)
    monkeypatch.setattr("campo_app.sandbox.access.directory", lambda *args: directory)

    desired = lifecycle.sandbox_settings(lab, file)
    assert desired["access"]["caddy_directory"] == str(directory / "browser")
    assert desired["access"]["domain"] == "campo.example.test"
    settings.atomic_json(lab.pending, {"mode": "install", "target": desired})
    host.write_text(host.read_text().replace("campo.example.test", "new.example.test"))
    assert lifecycle.sandbox_settings(lab, file)["access"] == desired["access"]
    lab.pending.unlink()

    yaml_file(file, OLD, "access: false\n")
    lifecycle.apply(lab, file)
    assert "access" not in lab.read()
    yaml_file(file, OLD)
    assert "access" not in lifecycle.sandbox_settings(lab, file)


def test_applied_sandbox_keeps_browser_access_after_host_change(
    lab, tmp_path, monkeypatch, capsys
):
    directory = tmp_path / "config/campo"
    directory.mkdir(parents=True)
    host = directory / "host.yml"
    host.write_text(
        "access: {domain: original.example.test, port: 8443, caddy_directory: browser}\n"
    )
    file = yaml_file(tmp_path / "work.yml", OLD)
    monkeypatch.setattr(lab, "instance_status", lambda: None)
    monkeypatch.setattr(lab, "manage", lambda *args, **kwargs: None)
    monkeypatch.setattr("campo_app.sandbox.access.directory", lambda *args: directory)
    monkeypatch.setattr(lab, "publish_access", lambda *args: None)

    lifecycle.apply(lab, file)
    original = lab.read()
    assert original["access"]["domain"] == "original.example.test"
    assert original["access"]["port"] == 8443
    capsys.readouterr()

    host.write_text(
        "access: {domain: changed.example.test, port: 9443, caddy_directory: other}\n"
    )
    lifecycle.review(lab, file)
    assert "No YAML settings changed" in capsys.readouterr().out
    monkeypatch.setattr(lab, "instance_status", lambda: "Running")
    lifecycle.apply(lab, file)
    assert lab.read()["access"] == original["access"]
    assert lab.read()["instance_id"] == original["instance_id"]


def test_legacy_review_and_apply_keep_identity(lab, tmp_path, capsys):
    legacy = {
        "revision": OLD,
        "ports": {"paperclip": 3100},
        "instance_id": "original",
        "base": None,
    }
    settings.atomic_json(lab.state, legacy)
    lifecycle.review(lab, None)
    proposed = tmp_path / "exported.yaml"
    proposed.write_text(capsys.readouterr().out)
    lifecycle.apply(lab, proposed)
    assert lab.read()["instance_id"] == "original"
    assert lab.read()["ports"] == legacy["ports"]
    assert not lab.pending.exists()


def test_upgrade_dependency_failure_leaves_running_sandbox_untouched(
    lab, tmp_path, monkeypatch
):
    settings.atomic_json(lab.state, {"revision": OLD})
    proposal = yaml_file(tmp_path / "target.yaml", NEW)

    def fail(_lab, _target):
        raise RuntimeError("fixture builder failure")

    monkeypatch.setattr(upgrade, "inputs", fail)
    monkeypatch.setattr(
        lab, "run", lambda *args: pytest.fail("do not stop before staging")
    )
    with pytest.raises(RuntimeError, match="fixture builder failure"):
        lifecycle.apply(lab, proposal)
    assert not lab.pending.exists()
    assert lab.read()["revision"] == OLD


def test_verification_failure_restores_snapshot_and_can_retry(
    lab, tmp_path, monkeypatch
):
    original = {"revision": OLD, "instance_id": "stable", "ports": {"forgejo": 3300}}
    settings.atomic_json(lab.state, original)
    proposal = yaml_file(tmp_path / "target.yaml", NEW)
    calls: list[str | tuple[str, ...]] = []
    monkeypatch.setattr(upgrade, "inputs", lambda _lab, _target: calls.append("inputs"))
    monkeypatch.setattr(
        lab, "manage", lambda _target, mode, **kwargs: calls.append(mode)
    )
    monkeypatch.setattr(lab, "run", lambda *args: calls.append(args[:2]))
    monkeypatch.setattr(lab, "shutdown_for_snapshot", lambda: calls.append("shutdown"))
    monkeypatch.setattr(lab, "resume", lambda config: calls.append(config["revision"]))

    def fail_target(config):
        if config["revision"] == NEW:
            raise RuntimeError("fixture health failure")

    monkeypatch.setattr(lab, "check_ready", fail_target)
    evidence = tmp_path / "evidence"

    def collect(*_):
        calls.append("diagnostics")
        return evidence

    monkeypatch.setattr(diagnostics, "collect", collect)
    monkeypatch.setattr(
        diagnostics,
        "remove_release",
        lambda _lab, revision, applied: calls.append(("remove", revision, applied)),
    )
    with pytest.raises(
        RuntimeError, match=r"restored.*fixture health failure.*Diagnostics: .*evidence"
    ):
        lifecycle.apply(lab, proposal)
    assert lab.read()["revision"] == OLD
    assert calls == [
        "inputs",
        "idle",
        "shutdown",
        ("snapshot", "create"),
        "upgrade",
        "diagnostics",
        "shutdown",
        ("snapshot", "apply"),
        OLD,
        ("remove", NEW, OLD),
    ]
    assert not lab.pending.exists()

    monkeypatch.setattr(lab, "check_ready", lambda config: None)
    lifecycle.apply(lab, proposal)
    assert lab.read()["instance_id"] == original["instance_id"]
    assert lab.read()["ports"] == original["ports"]
    assert lab.read()["revision"] == NEW
    assert ("snapshot", "delete") in calls
    assert not lab.pending.exists()


def test_keep_failed_leaves_the_update_for_inspection(lab, tmp_path, monkeypatch):
    settings.atomic_json(lab.state, {"revision": OLD})
    proposal = yaml_file(tmp_path / "target.yaml", NEW)
    calls: list[Any] = []
    monkeypatch.setattr(upgrade, "inputs", lambda *_: None)
    monkeypatch.setattr(lab, "manage", lambda _target, mode, **kwargs: None)
    monkeypatch.setattr(lab, "run", lambda *args: calls.append(args[:2]))
    monkeypatch.setattr(lab, "shutdown_for_snapshot", lambda: None)
    monkeypatch.setattr(diagnostics, "collect", lambda *_: tmp_path)

    def fail(config):
        raise RuntimeError("fixture restart failure")

    monkeypatch.setattr(lab, "check_ready", fail)
    with pytest.raises(RuntimeError, match=r"left in place.*sandbox recover"):
        lifecycle.apply(lab, proposal, keep_failed=True)
    assert ("snapshot", "apply") not in calls
    assert json.loads(lab.pending.read_text())["mode"] == "upgrade"
    assert lab.read()["revision"] == OLD


def test_diagnostics_redact_values_but_keep_names():
    text = (
        "CAMPO_MODEL_API_KEY=abc123\n"
        "  api_key: null\n"
        "  token: hunter2\n"
        "Authorization: Bearer xyz\n"
        "CLAUDE_CODE_OAUTH_TOKEN\n"
        "seen sk-ant-oat01-secretvalue in output\n"
        "gateway_state: stopped\n"
    )
    redacted = diagnostics.redact(text)
    for secret in ("abc123", "hunter2", "xyz", "secretvalue"):
        assert secret not in redacted
    assert "api_key: null" in redacted
    assert "CLAUDE_CODE_OAUTH_TOKEN" in redacted
    assert "gateway_state: stopped" in redacted
    assert diagnostics.redact_mapping({"api_key_file": "/k", "token": "t"}) == {
        "api_key_file": "/k",
        "token": "<redacted>",
    }


def test_diagnostics_name_the_guest_recipe_error(tmp_path):
    # The Compose step hides its result with no_log; Ansible still prints the cause.
    report = (
        "\n===== recipe errors =====\n"
        "TASK [component : Apply native Compose project] ****\n"
        "[ERROR]: Task failed: Module failed: General error: container "
        "campo-sandbox-paperclip-slot-11005-dashboard-1 is unhealthy\n"
        "\n===== disk =====\n"
        "[ERROR]: not from the recipe\n"
    )
    cause = "General error: container campo-sandbox-paperclip-slot-11005-dashboard-1 is unhealthy"
    assert diagnostics.guest_error(report) == cause
    fatal = (
        "===== recipe errors =====\n"
        'fatal: [localhost]: FAILED! => {"changed": false, "msg": "port in use"}\n'
    )
    assert diagnostics.guest_error(fatal) == "port in use"
    assert diagnostics.guest_error("===== recipe errors =====\n") is None

    (tmp_path / "summary.txt").write_text(f"operation: upgrade\nguest error: {cause}\n")
    error = RuntimeError("A guest command returned non-zero exit status 1.")
    assert diagnostics.failure_line(error, tmp_path) == cause
    assert diagnostics.failure_line(error) == str(error)


def test_failed_release_is_removed_only_when_unused(lab, monkeypatch, capsys):
    sent: list[tuple[str, ...]] = []

    def guest(*args, capture=False):
        sent.append(args)
        return b"removed\n"

    monkeypatch.setattr(lab, "guest", guest)
    diagnostics.remove_release(lab, OLD, OLD)
    diagnostics.remove_release(lab, "../etc", OLD)
    assert sent == []
    diagnostics.remove_release(lab, NEW, OLD)
    assert sent[0][-2:] == (NEW, diagnostics.RELEASES)
    assert "docker inspect" in sent[0][3]
    assert "Removed the staged files" in capsys.readouterr().out


def test_recover_interrupted_snapshot_restores_last_applied_revision(lab, monkeypatch):
    tag = "campo-" + "a" * 32
    settings.atomic_json(lab.state, {"revision": OLD})
    settings.atomic_json(lab.pending, {"mode": "upgrade", "snapshot": tag})
    calls = []
    monkeypatch.setattr(lab, "run", lambda *args: calls.append(args))
    lifecycle.recover(lab)
    assert calls[-1] == ("snapshot", "apply", lab.name, "--tag", tag)
    assert lab.read()["revision"] == OLD
    assert not lab.pending.exists()


def test_removing_vault_uses_recoverable_update_and_clears_state(
    lab, tmp_path, monkeypatch
):
    original = {
        "revision": OLD,
        "instance_id": "stable",
        "ports": {"forgejo": 3300},
        "vault": {"path": str(tmp_path / "notes")},
    }
    settings.atomic_json(lab.state, original)
    calls = []
    monkeypatch.setattr(
        lab, "manage", lambda _target, mode, **kwargs: calls.append(mode)
    )
    monkeypatch.setattr(lab, "run", lambda *args: calls.append(args[:2]))
    lifecycle.apply(lab, yaml_file(tmp_path / "local.yaml", OLD))
    assert calls == ["idle", ("snapshot", "create"), "vault"]
    assert "vault" not in lab.read()
    assert lab.read()["instance_id"] == original["instance_id"]
    assert lab.read()["ports"] == original["ports"]


def test_reuses_only_admitted_inputs_with_matching_pins(guest):
    previous = guest / "previous/inputs"
    previous.mkdir(parents=True)
    (previous / ".admitted").touch()
    manifest = previous / "manifest.json"
    target = guest / "target"
    target.mkdir()
    settings.atomic_json(manifest, {"inputs": "different"})
    assert not bundle.reuse(target, previous)
    settings.atomic_json(manifest, {"inputs": "current"})
    assert not bundle.reuse(target, previous)
    settings.atomic_json(
        manifest, {"inputs": "current", "managed_hermes_image": "fixture"}
    )
    assert bundle.reuse(target, previous)
    assert (target / "inputs").resolve() == previous


def test_admit_explains_stale_bundle_before_loading_images(guest):
    stage = guest / "inputs"
    stage.mkdir()
    (stage / ".admitted").touch()
    settings.atomic_json(stage / "manifest.json", {"inputs": "current"})
    with pytest.raises(RuntimeError, match=r"predates managed Hermes.*Rebuild"):
        bundle.admit(guest)


def test_model_change_only_deploys_hermes_and_keeps_native_files(guest, monkeypatch):
    install.PRIVATE.mkdir()
    prefix = install.MODEL_KEY_ENV
    env = install.PRIVATE / "hermes.env"
    env.write_text(f"OTHER=unchanged\n{prefix}=old-fixture-key\n")
    profile = install.STATE / "hermes/roles/campo-agent/profiles/campo-agent"
    profile.mkdir(parents=True)
    (profile / "MEMORY.md").write_text("fixture memory")
    (profile / "config.yaml").write_text("model: local\n")
    variables: dict[str, Any] = {
        "stack_components": {
            "paperclip": {},
            "forgejo": {},
            "zulip": {},
            "hermes": {"roles": [{}]},
        },
        "stack_sensitive": {"hermes": {}},
    }
    path = install.PRIVATE / "inventory.json"
    settings.atomic_json(
        path,
        {"all": {"children": {"agent_stack": {"hosts": {"localhost": variables}}}}},
    )
    monkeypatch.setattr(
        install,
        "run",
        lambda *args, **kw: '{"model":"local","plugins":{"enabled":["zulip"]}}',
    )
    monkeypatch.setattr(guest_ops, "offline", lambda: True)
    firewall = []
    monkeypatch.setattr(install, "guarded_network", lambda **kw: firewall.append(kw))
    calls = []
    monkeypatch.setattr(
        install,
        "play",
        lambda variables, recipe="deploy", **kw: calls.append(
            (recipe, set(variables["stack_components"]))
        ),
    )
    monkeypatch.setattr(guest_ops, "verify_model", lambda *args: None)
    model = {"name": "new-model", "port": 4001, "transport": "responses"}
    request = {"model": model, "api_key": "new-fixture-key"}
    guest_ops.model_only(request)
    guest_ops.model_only(request)
    assert calls == [
        ("deploy", {"hermes"}),
        ("verify", set(variables["stack_components"])),
        ("verify", set(variables["stack_components"])),
    ]
    assert firewall == [{"offline": True, "install_tools": False}]
    role = guest_ops.inventory()["stack_components"]["hermes"]["roles"][0]
    assert role["configuration"]["model"]["default"] == "new-model"
    assert role["configuration"]["plugins"] == {"enabled": ["zulip"]}
    assert (profile / "MEMORY.md").read_text() == "fixture memory"
    assert env.read_text() == f"OTHER=unchanged\n{prefix}=new-fixture-key\n"
    assert "new-fixture-key" not in path.read_text()


@pytest.mark.parametrize(
    ("path", "expected"),
    [("/api/v1/version", "/api/healthz"), ("/custom-health", "/custom-health")],
)
def test_saved_forgejo_probe_migrates_only_the_old_default(guest, path, expected):
    install.PRIVATE.mkdir()
    endpoint = "http://127.0.0.1:40001"
    install.save_inventory(
        {
            "stack_components": {
                "forgejo": {"endpoint": endpoint, "health_url": endpoint + path}
            }
        },
        install.PRIVATE / "inventory.json",
    )

    assert (
        guest_ops.inventory()["stack_components"]["forgejo"]["health_url"]
        == endpoint + expected
    )


@pytest.mark.parametrize("network", ["isolation", "offline"])
def test_model_apply_preserves_network_policy(guest, monkeypatch, network):
    install.PRIVATE.mkdir()
    native_path = Path("/etc/nftables.conf")
    policy = (
        Path(__file__).resolve().parents[1] / f"campo_app/sandbox/{network}.nft"
    ).read_text()
    # Both policies have a narrower rejection rule for the model bridge.
    policy = policy.replace(
        "type filter hook forward priority -5; policy accept;",
        "type filter hook forward priority -5; policy accept;\n"
        '        iifname "campo-model" oifname @uplinks counter reject',
    )
    real_read_text = Path.read_text

    def read_text(path, *args, **kwargs):
        if path == native_path:
            return policy
        return real_read_text(path, *args, **kwargs)

    real_is_file = Path.is_file
    monkeypatch.setattr(Path, "read_text", read_text)
    monkeypatch.setattr(
        Path, "is_file", lambda path: path == native_path or real_is_file(path)
    )
    assert guest_ops.offline() is (network == "offline")
