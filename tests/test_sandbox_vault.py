"""Verify that notes are portable without trusting archive paths or metadata."""

import io
import tarfile

import pytest

from control_plane.sandbox import cli, settings, vault


@pytest.mark.parametrize("prepared", [False, True])
def test_vault_is_the_only_mount_on_cold_and_prepared_disks(tmp_path, prepared):
    from ruamel.yaml import YAML

    image = tmp_path / "prepared.qcow2" if prepared else None
    if image is not None:
        image.touch()
        image.with_suffix(".qcow2.sha256").write_text("a" * 64)
    folder = tmp_path / "team notes"
    config = YAML(typ="safe").load(
        cli.lima_config({}, image, folders=[("vault", folder)])
    )
    assert config["mountType"] == "9p"
    assert config["mounts"] == [
        {
            "location": str(folder),
            "mountPoint": "/mnt/campo-vault",
            "writable": True,
            "9p": {"securityModel": "mapped-xattr"},
        }
    ]


def test_vault_setting_persists_and_requires_a_separate_directory(tmp_path):
    file = tmp_path / "sandbox.yml"
    file.write_text("vault:\n  path: notes\n")
    desired = settings.load(file, default_revision=lambda: "a" * 40)
    assert settings.applied(desired) == desired
    state = tmp_path / "state"
    with pytest.raises(RuntimeError, match="external vault is missing"):
        vault.host_path(desired, state)
    notes = tmp_path / "notes"
    notes.mkdir()
    assert vault.host_path(desired, state) == notes.resolve()
    with pytest.raises(ValueError, match="outside Campo's sandbox state"):
        vault.host_path(desired, notes)


def test_vault_mount_edits_preserve_unrelated_mounts(tmp_path):
    notes = tmp_path / "team notes"
    other = {"location": "/srv/other", "mountPoint": "/mnt/other", "writable": False}
    live = {"mountType": "9p", "mounts": [other, vault.lima_mount(notes)]}
    assert vault.lima_edits(live, notes) == []
    assert vault.lima_edits(live, None) == [
        '.mounts = [{"location": "/srv/other", "mountPoint": "/mnt/other", "writable": false}]'
    ]
    with pytest.raises(RuntimeError, match="shared folders need 9p"):
        vault.lima_edits(live | {"mountType": "virtiofs"}, notes)


def test_vault_worker_rebind_keeps_private_store(tmp_path):
    store = {"type": "volume", "source": "agent-store", "target": "/opt/data"}
    environment = {"CAMPO_VAULT": "/opt/knowledge"}
    worker = {
        "environment": environment,
        "volumes": [store, "/mnt/campo-vault:/opt/knowledge", "/srv/task:/opt/task:ro"],
    }
    vault.bind_worker(worker, tmp_path)
    assert worker["volumes"] == [
        store,
        "/srv/task:/opt/task:ro",
        f"{tmp_path}:/opt/knowledge",
    ]
    assert environment["CAMPO_VAULT"] == "/opt/knowledge"
    assert environment["HERMES_WRITE_SAFE_ROOT"] == "/opt/data:/opt/knowledge"

    vault.bind_worker(worker, None)
    assert worker["volumes"] == [store, "/srv/task:/opt/task:ro"]
    assert "CAMPO_VAULT" not in environment
    assert "HERMES_WRITE_SAFE_ROOT" not in environment


def test_hermes_compose_template_grants_vault_write_root_only_when_mounted():
    import hashlib
    import json
    from pathlib import Path

    from jinja2 import Environment

    env = Environment(autoescape=False)  # noqa: S701 -- Compose YAML template

    def hash_filter(val: object, alg: str = "sha256") -> str:
        return hashlib.new(alg, str(val).encode()).hexdigest()

    env.filters["hash"] = hash_filter
    env.filters["to_json"] = json.dumps
    template = env.from_string(
        (
            Path(__file__).resolve().parents[1]
            / "components/agent-runtime/hermes/deploy/templates/hermes.compose.yml.j2"
        ).read_text()
    )
    base_vars = {
        "component_hermes_image": "hermes:pinned",
        "component_hermes_configurations": {"lead": {}},
        "component_root": "/srv/stack/hermes",
        "stack_root": "/srv/stack",
        "component": {"value": {"roles": [{"profile": "lead", "port": 8642}]}},
    }

    without_vault = template.render(**base_vars, stack_shared_vault=False)
    assert "CAMPO_VAULT" not in without_vault
    assert "HERMES_WRITE_SAFE_ROOT" not in without_vault

    with_vault = template.render(**base_vars, stack_shared_vault=True)
    assert "CAMPO_VAULT: /opt/knowledge" in with_vault
    assert "HERMES_WRITE_SAFE_ROOT: /opt/data:/opt/knowledge" in with_vault


def test_vault_keeps_notes_and_excludes_desktop_settings(tmp_path):
    output = io.BytesIO()
    with tarfile.open(fileobj=output, mode="w") as archive:
        for name in ("notes/Decision.md", ".obsidian/community-plugins.json"):
            note = tarfile.TarInfo(name)
            content = b"[[Index]]\n"
            note.size = len(content)
            archive.addfile(note, io.BytesIO(content))
    output.seek(0)
    copy = tmp_path / "vault"
    vault.extract(output, copy)
    assert (copy / "notes/Decision.md").read_text() == "[[Index]]\n"
    assert not (copy / ".obsidian").exists()
    assert (copy / "notes/Decision.md").stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize(
    ("name", "entry_type"),
    [
        ("../outside.md", tarfile.REGTYPE),
        ("/absolute.md", tarfile.REGTYPE),
        ("shortcut.md", tarfile.SYMTYPE),
        ("linked.md", tarfile.LNKTYPE),
    ],
)
def test_unsafe_archive_leaves_no_export(tmp_path, name, entry_type):
    output = io.BytesIO()
    with tarfile.open(fileobj=output, mode="w") as archive:
        archive.addfile(tarfile.TarInfo("Index.md"))
        member = tarfile.TarInfo(name)
        member.type = entry_type
        member.linkname = "Index.md"
        archive.addfile(member)
    output.seek(0)
    copy = tmp_path / "vault"
    with pytest.raises(ValueError, match="Unsafe vault entry"):
        vault.extract(output, copy)
    assert not copy.exists()
    assert not (tmp_path / "outside.md").exists()
