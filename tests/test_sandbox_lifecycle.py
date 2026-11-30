"""Exercise the apply journal and guest configuration against disposable fixtures."""

from pathlib import Path
from typing import Any

import pytest

from sandbox import cli, install, lifecycle, settings
from sandbox import guest as guest_ops

OLD = "a" * 40
NEW = "b" * 40


def yaml_file(path, revision, extra=""):
    path.write_text(f'revision: "{revision}"\n{extra}')
    return path


def test_yaml_rejects_inline_credentials_and_duplicate_keys(tmp_path):
    path = tmp_path / "sandbox.yaml"
    yaml_file(path, OLD, "model: {name: local, port: 4000, api_key: synthetic}\n")
    with pytest.raises(ValueError, match="Invalid model mapping") as rejected:
        settings.load(path)
    assert "synthetic" not in str(rejected.value)
    yaml_file(path, OLD, "vm: {cpus: 3, cpus: 4}\n")
    with pytest.raises(ValueError, match="duplicate"):
        settings.load(path)
    yaml_file(
        path,
        OLD,
        "model: {name: fixture, port: 4000, transport: responses, api_key_file: endpoint.key}\n",
    )
    config = settings.load(path)
    assert config["model"]["api_key_file"] == str(tmp_path / "endpoint.key")
    assert config["vm"] == settings.DEFAULT_VM


@pytest.fixture
def lab(tmp_path, monkeypatch):
    sandbox = cli.Sandbox("unused-lima", tmp_path, "campo-test")
    for name in (
        "boot",
        "check_ready",
        "validate_revision",
        "stage_source",
        "upload_bundle",
        "urls",
        "resume",
    ):
        monkeypatch.setattr(sandbox, name, lambda *args, **kwargs: None)
    monkeypatch.setattr(sandbox, "instance_status", lambda: "Running")
    return sandbox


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
    lifecycle.apply(lab, proposed, None)
    assert lab.read()["instance_id"] == "original"
    assert lab.read()["ports"] == legacy["ports"]
    assert not lab.pending.exists()


def test_upgrade_missing_inputs_fails_before_boot(lab, tmp_path, monkeypatch):
    settings.atomic_json(lab.state, {"revision": OLD})
    proposal = yaml_file(tmp_path / "target.yaml", NEW)
    backup = tmp_path / "backup.json"
    settings.atomic_json(
        backup, {"id": "test", "verified": True, "restore_tested": True}
    )
    monkeypatch.setattr(
        lab, "boot", lambda *args, **kwargs: pytest.fail("not a staging-ready upgrade")
    )
    with pytest.raises(RuntimeError, match="Missing offline dependency bundle"):
        lifecycle.apply(lab, proposal, backup)
    assert not lab.pending.exists()
    assert lab.read()["revision"] == OLD


def test_verification_failure_then_recovery_and_retry(lab, tmp_path, monkeypatch):
    original = {"revision": OLD, "instance_id": "stable", "ports": {"forgejo": 3300}}
    settings.atomic_json(lab.state, original)
    proposal = yaml_file(tmp_path / "target.yaml", NEW)
    backup = tmp_path / "backup.json"
    restore = tmp_path / "restore.json"
    settings.atomic_json(
        backup, {"id": "test", "verified": True, "restore_tested": True}
    )
    settings.atomic_json(restore, {"id": "wrong", "native_restore_complete": True})
    bundles = tmp_path / "bundles"
    bundles.mkdir()
    (bundles / f"{NEW}.tar").touch()
    calls = []
    monkeypatch.setattr(
        lab,
        "manage",
        lambda target, mode, **kwargs: calls.append((target, mode, kwargs)),
    )

    def fail_target(config):
        if config["revision"] == NEW:
            raise RuntimeError("fixture health failure")

    monkeypatch.setattr(lab, "check_ready", fail_target)
    with pytest.raises(RuntimeError, match="fixture health failure"):
        lifecycle.apply(lab, proposal, backup)
    assert lab.read() == original
    assert [mode for _, mode, _ in calls] == ["preflight", "upgrade"]
    with pytest.raises(RuntimeError, match="identify the backup"):
        lifecycle.recover(lab, restore)
    settings.atomic_json(restore, {"id": "test", "native_restore_complete": True})
    lifecycle.recover(lab, restore)
    assert calls[2][1] == "recover"
    assert calls[2][2]["transaction"] == calls[1][2]["transaction"]
    assert lab.read() == original
    assert not lab.pending.exists()

    monkeypatch.setattr(lab, "check_ready", lambda config: None)
    lifecycle.apply(lab, proposal, backup)
    assert lab.read()["instance_id"] == original["instance_id"]
    assert lab.read()["ports"] == original["ports"]
    assert lab.read()["revision"] == NEW
    assert not lab.pending.exists()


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
    monkeypatch.setattr(guest_ops, "check_model", lambda *args: None)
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
        Path(__file__).resolve().parents[1] / f"sandbox/{network}.nft"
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
