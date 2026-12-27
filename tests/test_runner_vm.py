"""Check the A1 Runner VM launcher and the execution verifier enrollment."""

import argparse
import hashlib
import io
import json
import tarfile
import types
from pathlib import Path
from typing import Any, cast

import pytest

from control_plane.sandbox import (
    actions,
    cli,
    lifecycle,
    runner_memory,
    runner_vm,
    settings,
    testenv,
    upgrade,
)

ROOT = Path(__file__).resolve().parents[1]
CHECK_ID = "sha256:" + "c" * 64
BASE_ID = "sha256:" + "b" * 64
TAGS = {"campo-offline": "campo-check:pinned", "campo-lan": "campo-runner-base:pinned"}
IDS = {"campo-offline": CHECK_ID, "campo-lan": BASE_ID}
RUNNERS = [
    {"label": label, "id": index, "uuid": f"uuid-{label}", "token": f"reg-{label}"}
    for index, label in enumerate(actions.LABELS, 1)
]


def test_runner_nic_has_no_inbound_path_and_one_forgejo_relay():
    nic = testenv.network(None, None, 3000).split(",")
    assert "restrict=on" in nic
    assert not any(item.startswith("hostfwd=") for item in nic)
    assert [item for item in nic if item.startswith("guestfwd=")] == [
        "guestfwd=tcp:192.168.5.2:3000-cmd:/usr/bin/nc -w 15 127.0.0.1 3000"
    ]
    with_packages = testenv.network(None, 18443, 3000)
    assert with_packages.count("guestfwd=") == 2
    assert "hostfwd=" not in with_packages


def qemu_command(monkeypatch, tmp_path, **size):
    calls = []
    monkeypatch.setattr(testenv, "run", lambda _d, *args, **_k: calls.append(args))
    (tmp_path / "environment.json").write_text(
        json.dumps({"id": "a" * 32, "role": "runner"})
    )
    testenv.start_qemu(tmp_path, testenv.network(None, None, 3000), **size)
    return list(calls[0])


def test_the_runner_shares_the_test_vm_qemu_path_at_its_own_size(monkeypatch, tmp_path):
    command = qemu_command(
        monkeypatch,
        tmp_path,
        cpus=2,
        memory_gib=4,
        drives=("if=virtio,format=raw,readonly=on,file=runner.tar",),
    )
    assert f"--unit=campo-runner-{'a' * 32}.service" in command
    assert command[command.index("-smp") + 1] == "2"
    assert command[command.index("-m") + 1] == "4G"
    assert "--property=MemoryMax=6G" in command
    assert "if=virtio,format=raw,readonly=on,file=runner.tar" in command
    assert any(
        item.startswith("on,obsolete=deny,elevateprivileges=allow") for item in command
    )


def test_the_test_role_keeps_its_size(monkeypatch, tmp_path):
    command = qemu_command(monkeypatch, tmp_path)
    assert command[command.index("-smp") + 1] == "3"
    assert command[command.index("-m") + 1] == "8G"
    assert "--property=MemoryMax=10G" in command


def test_a_role_cannot_exceed_the_shared_vm_budget(monkeypatch, tmp_path):
    with pytest.raises(ValueError, match="budget"):
        qemu_command(monkeypatch, tmp_path, cpus=4)


def test_each_lane_runs_one_label_and_offline_has_no_network():
    configs = {
        runner["label"]: runner_vm.runner_config(3000, runner, {"tags": TAGS})
        for runner in RUNNERS
    }
    assert configs["campo-offline"]["container"]["network"] == "none"
    assert configs["campo-lan"]["container"]["network"] == ""
    for label, config in configs.items():
        (connection,) = config["server"]["connections"].values()
        assert connection["url"] == "http://192.168.5.2:3000"
        assert connection["labels"] == [f"{label}:docker://{TAGS[str(label)]}"]
        assert connection["token_url"] == f"file:/opt/campo-runner/{label}.token"
        assert config["container"]["privileged"] is False
        assert config["container"]["docker_host"] == "-"
        assert config["container"]["valid_volumes"] == ["campo-check-*"]
        assert (
            "--tmpfs=/tmp:rw,exec,nosuid,nodev,size=1g"
            in config["container"]["options"]
        )
        assert "--init" in config["container"]["options"].split()
    assert "ubuntu" not in json.dumps(configs)


@pytest.mark.parametrize(
    ("cpus", "memory", "expected"),
    [(1, 2, 1), (2, 4, 1), (3, 5, 1), (3, 6, 2), (2, 8, 2), (3, 8, 2)],
)
def test_capacity_uses_both_vm_limits_without_saving_a_default(cpus, memory, expected):
    size = {"cpus": cpus, "memory_gib": memory}
    saved = actions.parse({"runner": size})["runner"]
    assert saved == size
    assert actions.offline_capacity(saved) == expected


@pytest.mark.parametrize("value", [None, False, True, 0, 4, 2.0, "2"])
def test_capacity_requires_an_integer_from_one_to_three(value):
    with pytest.raises(ValueError, match=r"actions\.runner\.capacity"):
        actions.parse({"runner": {"capacity": value}})


def test_every_job_sees_the_docs_check_switch():
    for runner in RUNNERS:
        on = runner_vm.runner_config(3000, runner, {"tags": TAGS})
        off = runner_vm.runner_config(3000, runner, {"tags": TAGS, "docs": False})
        assert on["runner"]["envs"] == {actions.DOCS_SWITCH: "on"}
        assert off["runner"]["envs"] == {actions.DOCS_SWITCH: "off"}
    seed = runner_vm.seed_config(
        3000, RUNNERS, {"tags": TAGS, "ids": IDS, "docs": False}, "f" * 64, None
    )
    configs = [
        json.loads(item["content"])
        for item in seed["write_files"]
        if item["path"].endswith(".yml")
    ]
    assert configs
    assert all(c["runner"]["envs"][actions.DOCS_SWITCH] == "off" for c in configs)


def test_only_the_network_lane_learns_the_package_proxy():
    proxy = {
        "port": 18443,
        "ca": "synthetic certificate",
        "npm_path": "/repository/campo-npm/",
        "pypi_path": "/repository/campo-pypi/simple/",
        "minimum_age_days": 3,
    }
    seed = runner_vm.seed_config(
        3000, RUNNERS, {"tags": TAGS, "ids": IDS}, "f" * 64, proxy
    )
    envs = {
        Path(item["path"]).stem: json.loads(item["content"])["runner"]["envs"]
        for item in seed["write_files"]
        if item["path"].endswith(".yml")
    }
    assert envs["campo-offline"] == {actions.DOCS_SWITCH: "on"}
    assert envs["campo-lan"] == {
        actions.DOCS_SWITCH: "on",
        "PIP_INDEX_URL": "https://192.168.5.2:18443/repository/campo-pypi/simple/",
        "npm_config_registry": "https://192.168.5.2:18443/repository/campo-npm/",
        "CAMPO_PACKAGES_CA": "synthetic certificate",
    }


def test_the_seed_has_no_login_and_verifies_before_starting():
    seed = runner_vm.seed_config(
        3000, RUNNERS, {"tags": TAGS, "ids": IDS}, "f" * 64, None
    )
    assert "users" not in seed
    assert seed["ssh_pwauth"] is False
    files = {item["path"]: item for item in seed["write_files"]}
    for label in actions.LABELS:
        assert files[f"/opt/campo-runner/{label}.token"]["permissions"] == "0600"
        assert files[f"/opt/campo-runner/{label}.yml"]["permissions"] == "0600"
    script = files["/usr/local/sbin/campo-runner-boot"]["content"]
    start = script.index("systemctl enable")
    assert script.index("f" * 64 + "  /opt/campo-runner/forgejo-runner") < start
    for lane in actions.LABELS:
        assert script.index(f'= "{IDS[lane]}" ] || fail "image {lane}"') < start
        assert f"campo-runner@{lane}.service" in script
    assert seed["runcmd"][-1] == ["/usr/local/sbin/campo-runner-boot"]
    assert "VERIFIER_TOKEN" not in json.dumps(seed)


def test_the_binary_must_match_the_catalog_pin(tmp_path):
    binary = tmp_path / "forgejo-runner"
    binary.write_bytes(b"runner")
    pin = {"version": "v13.2.0", "sha256": hashlib.sha256(b"runner").hexdigest()}
    runner_vm.payload(tmp_path / "runner.tar", binary, pin)
    assert (tmp_path / "runner.tar").stat().st_size % 512 == 0
    with tarfile.open(tmp_path / "runner.tar") as bundle:
        (member,) = bundle.getmembers()
        assert (member.name, member.mode) == ("forgejo-runner", 0o755)
    with pytest.raises(ValueError, match="does not match"):
        runner_vm.payload(tmp_path / "bad.tar", binary, pin | {"sha256": "0" * 64})


def test_the_catalog_runner_pin_is_read():
    pin = runner_vm.runner_pin()
    assert pin["version"] == "v13.2.0"
    assert len(pin["sha256"]) == 64


def docker_archive(
    path: Path,
    manifest: list[dict[str, Any]],
    index: dict[str, Any] | None = None,
) -> Path:
    with tarfile.open(path, "w") as bundle:
        for name, payload in (("manifest.json", manifest), ("index.json", index)):
            if payload is None:
                continue
            data = json.dumps(payload).encode()
            info = tarfile.TarInfo(name)
            info.size = len(data)
            bundle.addfile(info, io.BytesIO(data))
    return path


def test_image_tags_come_from_the_archive_for_each_pinned_id(tmp_path):
    archive = docker_archive(
        tmp_path / "images.tar",
        [
            {"Config": f"blobs/sha256/{'c' * 64}", "RepoTags": [TAGS["campo-offline"]]},
            {"Config": f"{'b' * 64}.json", "RepoTags": [TAGS["campo-lan"]]},
        ],
    )
    assert runner_vm.image_tags(archive, IDS) == TAGS


def test_image_tags_also_accepts_oci_index_digests(tmp_path):
    archive = docker_archive(
        tmp_path / "oci.tar",
        [
            {"Config": f"blobs/sha256/{'1' * 64}", "RepoTags": [TAGS["campo-offline"]]},
            {"Config": f"blobs/sha256/{'2' * 64}", "RepoTags": [TAGS["campo-lan"]]},
        ],
        index={
            "manifests": [
                {
                    "digest": CHECK_ID,
                    "annotations": {
                        "io.containerd.image.name": f"docker.io/library/{TAGS['campo-offline']}"
                    },
                },
                {
                    "digest": BASE_ID,
                    "annotations": {
                        "io.containerd.image.name": f"docker.io/library/{TAGS['campo-lan']}"
                    },
                },
            ]
        },
    )
    assert runner_vm.image_tags(archive, IDS) == TAGS


@pytest.mark.parametrize(
    "manifest",
    [
        [{"Config": f"blobs/sha256/{'c' * 64}", "RepoTags": ["campo-check:pinned"]}],
        [
            {"Config": f"blobs/sha256/{'c' * 64}", "RepoTags": ["a:1", "b:2"]},
            {"Config": f"blobs/sha256/{'b' * 64}", "RepoTags": ["c:3"]},
        ],
        [
            {"Config": f"blobs/sha256/{'c' * 64}", "RepoTags": None},
            {"Config": f"blobs/sha256/{'b' * 64}", "RepoTags": ["c:3"]},
        ],
    ],
)
def test_an_archive_without_one_tag_per_pinned_image_is_refused(tmp_path, manifest):
    with pytest.raises(ValueError, match="exactly one"):
        runner_vm.image_tags(docker_archive(tmp_path / "images.tar", manifest), IDS)


@pytest.mark.parametrize(
    ("recorded", "problem"),
    [("unbuilt", "Record the built"), ("sha256:" + "d" * 64, "does not match")],
)
def test_the_check_image_follows_a_recorded_pin(
    monkeypatch, tmp_path, recorded, problem
):
    pin = tmp_path / "check-image.yml"
    pin.write_text(f"check_image:\n  image_id: {recorded}\n")
    monkeypatch.setattr(runner_vm, "CHECK_PIN", pin)
    with pytest.raises(ValueError, match=problem):
        runner_vm.check_image_id(CHECK_ID)
    pin.write_text(f"check_image:\n  image_id: {CHECK_ID}\n")
    assert runner_vm.check_image_id(CHECK_ID) == CHECK_ID
    with pytest.raises(ValueError, match="full image ID"):
        runner_vm.check_image_id("campo-check:latest")


def test_a_pin_bump_marks_the_runner_stale(monkeypatch, tmp_path):
    monkeypatch.setattr(runner_vm, "CHECK_PIN", tmp_path / "missing.yml")
    pin = runner_vm.runner_pin()
    assert runner_vm.stale({"runner_sha256": pin["sha256"]}) == []
    assert runner_vm.stale({"runner_sha256": "0" * 64}) == [
        f"forgejo-runner pin is now {pin['version']}"
    ]


def test_opting_in_is_refused_off_x86_64_linux():
    conf = actions.parse({"repositories": ["demo"]})
    with pytest.raises(ValueError, match="x86-64 Linux"):
        actions.require_runner_host(conf, "darwin", "arm64")
    with pytest.raises(ValueError, match="x86-64 Linux"):
        actions.require_runner_host(conf, "linux", "aarch64")
    assert actions.require_runner_host(conf, "linux", "x86_64") == conf
    off = actions.parse({})
    assert actions.require_runner_host(off, "darwin", "arm64") == off


def parsed(monkeypatch: pytest.MonkeyPatch, argv: list[str]) -> argparse.Namespace:
    seen: list[argparse.Namespace] = []
    monkeypatch.setattr("sys.argv", ["campo", "sandbox", *argv])
    monkeypatch.setattr(cli, "operate", lambda _parser, args: seen.append(args))
    cli.main()
    return seen[0]


def test_the_cli_offers_runner_create_with_pinned_inputs(monkeypatch):
    args = parsed(
        monkeypatch,
        [
            "runner",
            "create",
            "lab",
            "demo",
            "disk.qcow2",
            "--runner-binary",
            "forgejo-runner",
            "--images",
            "images.tar",
            "--check-image-id",
            CHECK_ID,
            "--base-image-id",
            BASE_ID,
        ],
    )
    assert (args.action, args.runner_action, args.repository) == (
        "runner",
        "create",
        "demo",
    )
    assert parsed(monkeypatch, ["runner", "destroy", "lab", "--withdraw"]).withdraw


def test_the_runner_vm_is_destroyed_before_its_sandbox(tmp_path):
    lab = cli.Sandbox("limactl", tmp_path, "campo-test")
    lab.state.write_text(json.dumps({"instance_id": "abc"}))
    runner_vm.directory(lab).mkdir()
    with pytest.raises(RuntimeError, match="Runner VM first"):
        lab.destroy()


def test_destroy_stops_the_vm_before_deleting_registrations(monkeypatch, tmp_path):
    order = []
    target = tmp_path / "runner"
    target.mkdir()
    (target / "environment.json").write_text(json.dumps({"repository": "demo"}))

    class Lab:
        def instance_status(self):
            return "Running"

    monkeypatch.setattr(testenv, "remove", lambda path: order.append("vm"))
    monkeypatch.setattr(runner_vm, "operation", lambda _lab, _alias: "op")
    monkeypatch.setattr(
        runner_vm, "enroll", lambda _lab, request: order.append(request["action"])
    )
    runner_vm.destroy(cast(Any, Lab()), target, withdraw=False)
    runner_vm.destroy(cast(Any, Lab()), target, withdraw=True)
    assert order == ["vm", "unregister", "vm", "withdraw"]


def test_no_repository_is_hardcoded():
    for module in ("runner_vm.py", "runner_enroll.py"):
        text = (ROOT / "control_plane/sandbox" / module).read_text()
        assert "campo-team/campo" not in text
        assert "ubuntu-" not in text


@pytest.mark.parametrize(
    ("mode", "expected_retired"),
    [("install", True), ("upgrade", True), ("reconfigure", False), ("resume", False)],
)
def test_apply_retires_runner_vm_only_on_install_and_upgrade(
    monkeypatch, tmp_path, mode, expected_retired
):
    lab = cli.Sandbox("limactl", tmp_path, "campo-test")
    monkeypatch.setattr(
        "control_plane.sandbox.update_idle.probe", lambda *_args, **_kwargs: None
    )
    lab.state.write_text(json.dumps({"instance_id": "abc"}))
    runner_dir = runner_vm.directory(lab)
    runner_dir.mkdir()
    retired: list[tuple[Path, bool]] = []

    class Stop(RuntimeError):
        pass

    monkeypatch.setattr(lifecycle, "sandbox_settings", lambda *_args: {})
    monkeypatch.setattr(lifecycle, "clear_completed", lambda _lab: None)
    monkeypatch.setattr(
        lifecycle, "operation", lambda _lab, _desired: (mode, {"revision": "abc123"})
    )
    monkeypatch.setattr(
        lifecycle,
        "pending_target",
        lambda _lab, _mode, proposed, _desired: dict(proposed),
    )
    monkeypatch.setattr(lab, "validate_revision", lambda _rev: None)
    monkeypatch.setattr(lab, "release_source", lambda _rev: "/src")
    monkeypatch.setattr(lifecycle, "preflight_models", lambda _target: {})
    monkeypatch.setattr(
        runner_vm,
        "destroy",
        lambda _lab, path, *, withdraw: retired.append((path, withdraw)),
    )
    monkeypatch.setattr(runner_memory, "require", lambda *_a: None)
    monkeypatch.setattr(upgrade, "prepare_update", lambda *_a, **_k: None)
    monkeypatch.setattr(lifecycle, "snapshot_before_update", lambda *_a, **_k: None)
    monkeypatch.setattr(
        lifecycle,
        "activate",
        lambda *_a, **_k: (_ for _ in ()).throw(Stop()),
    )
    monkeypatch.setattr(
        settings,
        "atomic_json",
        lambda *_a, **_k: (_ for _ in ()).throw(Stop()),
    )
    with pytest.raises(Stop):
        lifecycle.apply(lab, tmp_path / "sandbox.yml")
    assert retired == ([(runner_dir, False)] if expected_retired else [])


@pytest.mark.parametrize(
    "cfg", [{"cpus": 3, "memory_gib": 8}, {"cpus": 3, "memory_gib": 8, "capacity": 3}]
)
def test_create_forwards_offline_capacity(monkeypatch, tmp_path, cfg):
    for n in "ib":
        (tmp_path / n).touch()
    seen: dict[str, Any] = {}
    orig, saved = Path.is_file, actions.parse({"runner": cfg})["runner"]
    conf = {
        "actions": {"repositories": ["d"], "runner": saved},
        "ports": {"forgejo": 3000},
    }
    lab = cast(
        Any,
        types.SimpleNamespace(
            repository_state=tmp_path,
            instance_status=lambda: "Running",
            read=lambda: conf,
        ),
    )
    args = argparse.Namespace(
        repository="d",
        check_image_id=CHECK_ID,
        base_image_id=BASE_ID,
        images=tmp_path / "i",
        runner_binary=tmp_path / "b",
        disk=tmp_path / "d",
    )
    for k in ("payload", "wait_ready", "trigger_initial_check"):
        monkeypatch.setattr(runner_vm, k, lambda *_: None)
    monkeypatch.setattr(testenv, "require_kvm", lambda *_: None)
    monkeypatch.setattr(testenv, "prepare_disk", lambda *_: "base")
    monkeypatch.setattr(testenv, "network", lambda *_: [])
    monkeypatch.setattr(testenv, "write_seed", lambda _t, _n, s, role: seen.update(s=s))
    monkeypatch.setattr(testenv, "start_qemu", lambda _t, _n, **q: seen.update(q=q))
    pin = {"version": "1", "sha256": "f" * 64}
    monkeypatch.setattr(runner_vm, "runner_pin", lambda: pin)
    monkeypatch.setattr(runner_vm, "check_image_id", lambda x: x)
    monkeypatch.setattr(runner_vm, "image_tags", lambda *_: TAGS)
    monkeypatch.setattr(runner_vm, "operation", lambda *_: "op")
    monkeypatch.setattr(runner_vm, "enroll", lambda *_: {"runners": RUNNERS})
    monkeypatch.setattr(runner_vm, "directory", lambda _: tmp_path / "vm")
    monkeypatch.setattr(Path, "is_file", lambda s: s == Path("/usr/bin/nc") or orig(s))
    runner_vm.create(lab, args)
    caps = {
        Path(f["path"]).stem: json.loads(f["content"])["runner"]["capacity"]
        for f in seen["s"]["write_files"]
        if f["path"].endswith(".yml")
    }
    assert (caps, seen["q"]["cpus"], seen["q"]["memory_gib"]) == (
        {"campo-offline": cfg.get("capacity", 2), "campo-lan": 1},
        3,
        8,
    )
