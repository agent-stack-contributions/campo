"""Verify the folders a sandbox shares with its agents stay inside their bounds."""

import json
import os
import re
import stat
import struct
from pathlib import Path
from typing import Any

import pytest
from ruamel.yaml import YAML

from control_plane.sandbox import cli, doctor, file_checks, settings, vault


def _write_acl(path: Path, named_tag: int, named_perms: int, mask: int) -> None:
    """Give a test entry a POSIX access control list with one named user or group."""
    entries = [
        (0x01, 0o6, 0xFFFFFFFF),  # owner
        (0x04, 0o0, 0xFFFFFFFF),  # owning group
        (0x10, mask, 0xFFFFFFFF),  # mask over named users and groups
        (0x20, 0o0, 0xFFFFFFFF),  # everyone else
    ]
    # Named users sort after the owner; named groups sort after the owning group.
    entries.insert(1 if named_tag == 0x02 else 2, (named_tag, named_perms, 4242))
    body = struct.pack("<I", 2) + b"".join(
        struct.pack("<HHI", tag, perms, qualifier) for tag, perms, qualifier in entries
    )
    try:
        os.setxattr(path, "system.posix_acl_access", body)
    except OSError as error:
        pytest.skip(f"the filesystem cannot store access control lists: {error}")


def _sandbox(tmp_path: Path, body: str) -> dict[str, Any]:
    file = tmp_path / "sandbox.yml"
    file.write_text(body)
    return settings.load(file, default_revision=lambda: "a" * 40)


def test_files_setting_resolves_each_folder_beside_the_file(tmp_path):
    (tmp_path / "work/inputs").mkdir(parents=True)
    (tmp_path / "work/outputs").mkdir(parents=True)
    config = _sandbox(
        tmp_path, "files:\n  inputs: work/inputs\n  outputs: work/outputs\n"
    )
    assert config["files"] == {
        "inputs": str(tmp_path / "work/inputs"),
        "outputs": str(tmp_path / "work/outputs"),
    }
    # A nested folder is caught when the sandbox resolves its folders, below.
    nested = _sandbox(tmp_path, "files:\n  inputs: work\n  outputs: work/outputs\n")
    with pytest.raises(ValueError, match="must be separate directories"):
        vault.folders(nested, tmp_path / "state")
    with pytest.raises(ValueError, match="Invalid files mapping"):
        _sandbox(tmp_path, "files: work/inputs\n")


def test_files_are_off_until_the_configuration_asks_for_them(tmp_path):
    notes = tmp_path / "team notes"
    inputs = tmp_path / "inputs"
    outputs = tmp_path / "outputs"
    for folder in (inputs, outputs):
        folder.mkdir()
    assert vault.declared({"vault": {"path": str(notes)}}) == [("vault", notes)]
    assert vault.file_kinds({}) == []
    assert vault.applied_files({}) == {}

    config = {"files": {"inputs": str(inputs), "outputs": str(outputs)}}
    assert vault.file_kinds(config) == ["inputs", "outputs"]
    assert vault.applied_files(config) == {
        "inputs": "/mnt/campo-inputs",
        "outputs": "/mnt/campo-outputs",
    }
    without_folders = YAML(typ="safe").load(cli.lima_config({}))
    assert without_folders["mounts"] == []
    assert "mountType" not in without_folders


def test_lima_mounts_the_folders_read_only_and_writable(tmp_path):
    inputs = tmp_path / "inputs"
    outputs = tmp_path / "outputs"
    for folder in (inputs, outputs):
        folder.mkdir()
    folders = [("inputs", inputs), ("outputs", outputs)]
    config = YAML(typ="safe").load(cli.lima_config({}, folders=folders))
    assert config["mountType"] == "9p"
    assert config["mounts"] == [
        {
            "location": str(inputs),
            "mountPoint": "/mnt/campo-inputs",
            "writable": False,
            # Lima defaults a read-only 9p share to fscache, which can serve a
            # replaced file stale. mmap keeps the operator's edits visible.
            "9p": {"securityModel": "mapped-xattr", "cache": "mmap"},
        },
        {
            "location": str(outputs),
            "mountPoint": "/mnt/campo-outputs",
            "writable": True,
            "9p": {"securityModel": "mapped-xattr"},
        },
    ]


def test_dropping_a_folder_leaves_the_other_mounts_alone(tmp_path):
    inputs = tmp_path / "inputs"
    outputs = tmp_path / "outputs"
    for folder in (inputs, outputs):
        folder.mkdir()
    folders = [("inputs", inputs), ("outputs", outputs)]
    other = {"location": "/srv/other", "mountPoint": "/mnt/other", "writable": False}
    live = {
        "mountType": "9p",
        "mounts": [other] + [vault.lima_mount(path, kind) for kind, path in folders],
    }
    assert vault.lima_edits(live, folders) == []
    edits = vault.lima_edits(live, [("inputs", inputs)])
    assert edits == [
        '.mounts = [{"location": "/srv/other", "mountPoint": "/mnt/other", '
        f'"writable": false}}, {{"location": "{inputs}", "mountPoint": '
        '"/mnt/campo-inputs", "writable": false, "9p": {"securityModel": '
        '"mapped-xattr", "cache": "mmap"}}]'
    ]
    assert vault.lima_edits(live, []) == [
        '.mounts = [{"location": "/srv/other", "mountPoint": "/mnt/other", "writable": false}]'
    ]


def test_worker_binds_inputs_read_only_and_outputs_writable(tmp_path):
    inputs = tmp_path / "inputs"
    outputs = tmp_path / "outputs"
    store = {"type": "volume", "source": "agent-store", "target": "/opt/data"}
    environment = {"CAMPO_VAULT": "/opt/knowledge"}
    worker = {
        "environment": environment,
        "volumes": [store, "/mnt/campo-vault:/opt/knowledge", "/srv/task:/opt/task:ro"],
    }
    vault.bind_worker(worker, [("inputs", inputs), ("outputs", outputs)])
    assert worker["volumes"] == [
        store,
        "/srv/task:/opt/task:ro",
        f"{inputs}:/opt/files/inputs:ro",
        f"{outputs}:/opt/files/outputs",
    ]
    assert environment["CAMPO_INPUTS"] == "/opt/files/inputs"
    assert environment["CAMPO_OUTPUTS"] == "/opt/files/outputs"
    assert "CAMPO_VAULT" not in environment
    # Only the writable folders extend the write root Hermes will accept.
    assert environment["HERMES_WRITE_SAFE_ROOT"] == "/opt/data:/opt/files/outputs"

    vault.bind_worker(worker, [("inputs", inputs)])
    assert worker["volumes"] == [
        store,
        "/srv/task:/opt/task:ro",
        f"{inputs}:/opt/files/inputs:ro",
    ]
    assert environment["CAMPO_INPUTS"] == "/opt/files/inputs"
    assert "CAMPO_OUTPUTS" not in environment
    assert "HERMES_WRITE_SAFE_ROOT" not in environment


def test_a_sandbox_cannot_share_a_folder_it_does_not_own(tmp_path):
    state = tmp_path / "state"
    state.mkdir()
    home = tmp_path / "home"
    inputs = home / "work/inputs"
    outputs = home / "work/outputs"
    for folder in (inputs, outputs):
        folder.mkdir(parents=True)
    (state / "campo-other.json").write_text(
        json.dumps({"files": {"inputs": str(inputs), "outputs": str(outputs)}})
    )
    # Two sandboxes may read one inputs folder, but never write one folder.
    vault.require_mounts([("inputs", inputs)], state, "campo-mine")
    with pytest.raises(
        ValueError, match=re.escape("files.inputs and files.outputs cannot overlap")
    ):
        vault.require_mounts([("inputs", outputs)], state, "campo-mine")
    with pytest.raises(
        ValueError, match=re.escape("files.outputs and files.inputs cannot overlap")
    ):
        vault.require_mounts([("outputs", inputs)], state, "campo-mine")
    with pytest.raises(ValueError, match=re.escape("files.outputs cannot overlap")):
        vault.require_mounts([("outputs", outputs)], state, "campo-mine")


def test_folders_must_exist_and_stay_separate(tmp_path):
    state = tmp_path / "state"
    state.mkdir()
    home = tmp_path / "home"
    (home / "work/inputs").mkdir(parents=True)
    config = {
        "files": {"inputs": str(home / "work/inputs"), "outputs": str(home / "work")}
    }
    with pytest.raises(ValueError, match="must be separate directories"):
        vault.folders(config, state)
    missing = {"files": {"outputs": str(home / "work/absent")}}
    with pytest.raises(RuntimeError, match="The outputs folder is missing"):
        vault.folders(missing, state)
    inside = {"files": {"outputs": str(state / "outputs")}}
    with pytest.raises(ValueError, match="outside Campo's sandbox state directory"):
        vault.folders(inside, state)


def test_doctor_reports_the_folders_agents_can_reach(tmp_path):
    inputs = tmp_path / "inputs"
    outputs = tmp_path / "outputs"
    for folder in (inputs, outputs):
        folder.mkdir()
    assert file_checks.file_results(
        {"inputs": str(inputs), "outputs": str(outputs)}
    ) == [
        doctor.Result(
            "files inputs",
            str(inputs),
            False,
            "agents can write to a read-only folder",
            "Check that the folder is mounted read-only in the sandbox configuration "
            "and in the sandbox's mounts.",
        ),
        doctor.Result("files outputs", str(outputs), True, "agents can write here"),
    ]
    assert file_checks.file_results({"inputs": str(tmp_path / "absent")}) == [
        doctor.Result(
            "files inputs",
            str(tmp_path / "absent"),
            False,
            "the folder does not exist in this sandbox",
            "Create the folder on the host, then apply the sandbox again.",
        )
    ]
    assert not list(inputs.iterdir())


def test_doctor_accepts_a_read_only_inputs_folder(tmp_path, monkeypatch):
    inputs = tmp_path / "inputs"
    inputs.mkdir()

    def refuse(folder):
        raise PermissionError(13, "Read-only file system", str(folder))

    monkeypatch.setattr("control_plane.sandbox.file_checks._probe_create", refuse)
    assert file_checks.file_results({"inputs": str(inputs)}) == [
        doctor.Result("files inputs", str(inputs), True, "agents cannot write here")
    ]


def test_doctor_flags_an_outputs_folder_agents_cannot_write(tmp_path, monkeypatch):
    outputs = tmp_path / "outputs"
    outputs.mkdir()

    def refuse(folder):
        raise PermissionError(13, "Permission denied", str(folder))

    monkeypatch.setattr("control_plane.sandbox.file_checks._probe_create", refuse)
    results = file_checks.file_results({"outputs": str(outputs)})
    assert [result.ok for result in results] == [False]
    assert results[0].detail.startswith("agents cannot write here")


def test_folder_work_waits_until_the_requested_folders_are_mounted(tmp_path):
    config = {"files": {"outputs": str(tmp_path / "out")}}
    with pytest.raises(
        RuntimeError, match=re.escape("files.outputs is configured but not mounted")
    ):
        file_checks.require_guest_mounts("install", config)


def test_a_resume_keeps_working_when_the_folders_are_not_mounted(tmp_path):
    config = {"files": {"outputs": str(tmp_path / "out")}}
    file_checks.require_guest_mounts("resume", config)


def test_attaching_outputs_opens_the_folder_to_every_worker(tmp_path, monkeypatch):
    outputs = tmp_path / "outputs"
    outputs.mkdir()
    outputs.chmod(0o700)
    vault.open_outputs(outputs)
    assert stat.S_IMODE(outputs.stat().st_mode) == 0o1777
    # A folder that refuses the change stays usable.
    vault.open_outputs(tmp_path / "absent")
    # A guest request that declares outputs opens the folder once it is mounted.
    opened: list[Path] = []
    monkeypatch.setattr(vault, "require_mounted", lambda wanted: None)
    monkeypatch.setattr(vault, "open_outputs", lambda mount=None: opened.append(mount))
    file_checks.require_guest_mounts(
        "install", {"files": {"inputs": str(tmp_path / "in")}}
    )
    assert opened == []
    file_checks.require_guest_mounts("install", {"files": {"outputs": str(outputs)}})
    assert opened == [None]


@pytest.mark.parametrize(
    ("mode", "external_vault", "expected"),
    [
        ("upgrade", False, [("inputs", Path("/host/inputs"))]),
        ("resume", True, [("vault", vault.EXTERNAL_MOUNT)]),
        ("resume", False, []),
        ("detach", True, []),
    ],
)
def test_guest_checks_mounts_only_when_needed(
    mode, external_vault, expected, monkeypatch
):
    checked: list[tuple[str, Path]] = []
    monkeypatch.setattr(vault, "require_mounted", checked.extend)
    monkeypatch.setattr(vault, "open_outputs", lambda mount=None: None)
    file_checks.require_guest_mounts(
        mode, {"files": {"inputs": "/host/inputs"}, "external_vault": external_vault}
    )
    assert checked == expected


def test_files_warns_about_entries_agents_cannot_reach(tmp_path):
    outputs = tmp_path / "outputs"
    outputs.mkdir()
    outputs.chmod(0o755)
    (outputs / "private.csv").write_text("x")
    (outputs / "private.csv").chmod(0o600)
    (outputs / "sub").mkdir()
    (outputs / "sub").chmod(0o755)

    assert file_checks.unreachable(outputs) == ["private.csv"]
    assert any(
        "cannot read private.csv" in note
        for note in file_checks.notes("outputs", outputs, tmp_path)
    )
    check = file_checks.check("outputs", outputs)
    assert check.ok is False
    assert check.detail == "agents cannot read private.csv"


def test_files_looks_at_the_top_two_levels_only(tmp_path):
    inputs = tmp_path / "inputs"
    (inputs / "sub" / "deep").mkdir(parents=True)
    for folder in (inputs, inputs / "sub", inputs / "sub" / "deep"):
        folder.chmod(0o755)
    deep = inputs / "sub" / "deep" / "hidden.csv"
    deep.write_text("x")
    deep.chmod(0o600)

    assert file_checks.unreachable(inputs) == []
    (inputs / "sub" / "wide.csv").write_text("x")
    (inputs / "sub" / "wide.csv").chmod(0o600)
    assert file_checks.unreachable(inputs) == ["wide.csv"]


def test_files_warns_when_a_folder_shares_the_state_filesystem(tmp_path):
    outputs = tmp_path / "outputs"
    outputs.mkdir()
    outputs.chmod(0o755)
    assert any(
        "shares a filesystem with the sandbox state" in note
        for note in file_checks.notes("outputs", outputs, tmp_path)
    )


def test_the_free_space_warning_matches_the_design():
    assert file_checks.WORTH_WARNING == 10 * 1024**3


def test_the_compose_template_and_the_folder_table_describe_the_same_folders():
    """The host deployment and the sandbox VM must share one description.

    `FOLDERS` in `vault.py` drives the sandbox VM. The Ansible template writes
    the same folders for a component host by hand, so this test fails when the
    two describe different paths, variables or read-only flags.
    """
    root = Path(__file__).resolve().parents[1]
    template = (
        root / "components/agent-runtime/hermes/deploy/templates/hermes.compose.yml.j2"
    ).read_text()
    for kind, spec in vault.FOLDERS.items():
        assert f"      {spec['env']}: {spec['worker']}" in template, kind
    # A bind carries the read-only flag exactly when the table says so, and the
    # write-root list holds every folder a worker may write to.
    inputs, outputs = vault.FOLDERS["inputs"], vault.FOLDERS["outputs"]
    assert f"(stack_files_inputs + ':{inputs['worker']}:ro') | to_json" in template
    assert f"(stack_files_outputs + ':{outputs['worker']}') | to_json" in template
    assert "'/opt/data'" in template
    assert f"':{vault.FOLDERS['vault']['worker']}'" in template
    assert f"':{outputs['worker']}'" in template
    assert vault.WRITE_ROOT_BASE == "/opt/data"
    assert [kind for kind, spec in vault.FOLDERS.items() if not spec["writable"]] == [
        "inputs"
    ]


def test_require_guest_mounts_checks_vault_and_files_together(monkeypatch, tmp_path):
    """When both `external_vault` and `files` are set, require_guest_mounts checks both."""
    checked: list[list[tuple[str, Path]]] = []
    inputs = tmp_path / "inputs"
    outputs = tmp_path / "outputs"
    monkeypatch.setattr(
        vault, "require_mounted", lambda pairs: checked.append(list(pairs))
    )
    monkeypatch.setattr(vault, "open_outputs", lambda: None)
    file_checks.require_guest_mounts(
        "install",
        {
            "external_vault": True,
            "files": {"inputs": str(inputs), "outputs": str(outputs)},
        },
    )
    assert checked == [
        [
            ("vault", vault.EXTERNAL_MOUNT),
            ("inputs", inputs),
            ("outputs", outputs),
        ]
    ]


def test_files_ignores_entries_an_acl_opens_to_agents(tmp_path):
    outputs = tmp_path / "outputs"
    outputs.mkdir()
    outputs.chmod(0o755)
    shared = outputs / "shared.csv"
    shared.write_text("x")
    shared.chmod(0o600)
    _write_acl(shared, named_tag=0x02, named_perms=0o4, mask=0o4)
    folder = outputs / "shared-folder"
    folder.mkdir()
    folder.chmod(0o700)
    _write_acl(folder, named_tag=0x08, named_perms=0o5, mask=0o5)

    assert file_checks.unreachable(outputs) == []
    notes = file_checks.notes("outputs", outputs, tmp_path)
    assert not any("cannot read" in note for note in notes)
    assert file_checks.check("outputs", outputs).ok is True


def test_files_still_reports_entries_an_acl_does_not_open(tmp_path):
    outputs = tmp_path / "outputs"
    outputs.mkdir()
    outputs.chmod(0o755)
    secret = outputs / "secret.csv"
    secret.write_text("x")
    secret.chmod(0o600)
    # The named user has read and write, but the mask leaves only write.
    _write_acl(secret, named_tag=0x02, named_perms=0o6, mask=0o2)
    closed = outputs / "closed"
    closed.mkdir()
    closed.chmod(0o700)
    # The named group may list the folder but not enter it.
    _write_acl(closed, named_tag=0x08, named_perms=0o4, mask=0o4)

    assert file_checks.unreachable(outputs) == ["closed", "secret.csv"]


def test_files_warning_names_three_entries_and_counts_the_rest(tmp_path):
    outputs = tmp_path / "outputs"
    outputs.mkdir()
    outputs.chmod(0o755)
    names = ["a.csv", "b.csv", "c.csv", "d.csv", "e.csv"]
    for name in names:
        entry = outputs / name
        entry.write_text("x")
        entry.chmod(0o600)

    assert file_checks.unreachable(outputs) == names
    note = next(
        line
        for line in file_checks.notes("outputs", outputs, tmp_path)
        if "cannot read" in line
    )
    assert "cannot read a.csv, b.csv, c.csv and 2 more." in note
    assert "d.csv" not in note
    assert "e.csv" not in note
    check = file_checks.check("outputs", outputs)
    assert check.detail == "agents cannot read a.csv, b.csv, c.csv and 2 more"
