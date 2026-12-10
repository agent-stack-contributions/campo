"""The A1 Runner VM: one stateless Forgejo Actions runner beside a sandbox.

Reuses testenv.py's sealed-disk, cloud-init and QEMU path with no inbound SSH and
one slirp relay to Forgejo (plus the package proxy when configured). The runner's
Docker daemon is the VM's own, isolated from Campo's worker containers.
"""

import argparse
import hashlib
import json
import re
import subprocess
import sys
import tarfile
import time
from pathlib import Path
from secrets import token_hex
from typing import TYPE_CHECKING, Any

from control_plane.sandbox import actions, packages, settings, testenv
from control_plane.sandbox.health import MODEL_HOST
from control_plane.sandbox.release import ROOT, entrypoint

if TYPE_CHECKING:
    from control_plane.sandbox.cli import Sandbox

RUNNER_PIN = ROOT / "config/catalog/forgejo-runner.yml"
CHECK_PIN = ROOT / "config/catalog/check-image.yml"
# Matches the 64 GiB sparse sealed disk from `campo sandbox test prepare` (CoW overlay).
DISK_MAX_GIB = 64
READY_TIMEOUT = 600
IMAGE_ID = re.compile(r"sha256:[0-9a-f]{64}")
IMAGE_REF = re.compile(r"[a-z0-9][a-z0-9._/-]{0,127}:[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}")
INSTALL = "/opt/campo-runner"
# The runner timeout must stay at least twice the measured campo-check time.
JOB_TIMEOUT = "1h"
# Anonymous volumes (not tmpfs): Docker CopyToContainer writes /var/run/act scripts.
# Offline execute runs as USER 65534; LAN source/publish start as root and drop to
# 65534 via setpriv (SETUID/SETGID). CHOWN is omitted so jobs stay least-privilege;
# the runner's chown /workspace warning is non-fatal (retest execute + publish if changed).
JOB_OPTIONS = (
    "--read-only --tmpfs=/tmp:rw,nosuid,nodev,size=1g -v /run/act -v /workspace "
    "--cap-drop=ALL --cap-add=SETUID --cap-add=SETGID "
    "--security-opt=no-new-privileges --pids-limit=512"
)


def arguments(parser: argparse.ArgumentParser) -> None:
    sub = parser.add_subparsers(dest="runner_action", required=True)
    for action, help_text in (
        ("create", "Destroy any Runner VM, register a fresh one and start it"),
        ("status", "Show the Runner VM and its Forgejo registrations"),
        ("destroy", "Stop the Runner VM and delete its registrations"),
    ):
        command = sub.add_parser(action, help=help_text)
        command.add_argument("name", help="Campo sandbox")
        if action == "create":
            command.add_argument("repository", help="Opted-in repository alias")
            command.add_argument("disk", type=Path, help="Sealed Campo prepared disk")
            for flag, kind, desc in (
                ("--runner-binary", Path, "forgejo-runner binary matching pin"),
                ("--images", Path, "docker save archive with check and base images"),
                ("--check-image-id", str, "Pinned check image ID (sha256:...)"),
                ("--base-image-id", str, "Pinned runner base image ID (sha256:...)"),
            ):
                command.add_argument(flag, type=kind, required=True, help=desc)
        if action == "destroy":
            command.add_argument(
                "--withdraw", action="store_true", help="Also revoke verifier tokens"
            )


def directory(lab: "Sandbox") -> Path:
    return lab.state.with_suffix(f".{lab.read()['instance_id']}.runner")


def runner_pin() -> dict[str, str]:
    pin = settings.read_yaml(RUNNER_PIN)
    if not isinstance(pin, dict) or not isinstance(pin.get("forgejo_runner"), dict):
        raise ValueError(f"{RUNNER_PIN} has no forgejo_runner pin.")
    value = pin["forgejo_runner"]
    if not re.fullmatch(r"[0-9a-f]{64}", str(value.get("sha256", ""))):
        raise ValueError(f"{RUNNER_PIN} has no runner SHA-256.")
    return {key: str(item) for key, item in value.items()}


def _pinned_check_image() -> str | None:
    if not CHECK_PIN.is_file():
        return None
    pin = settings.read_yaml(CHECK_PIN)
    return (
        str(pin.get("check_image", {}).get("image_id", ""))
        if isinstance(pin, dict)
        else None
    )


def check_image_id(requested: str) -> str:
    """Return the check image ID; a recorded catalog pin must match it."""
    if not IMAGE_ID.fullmatch(requested):
        raise ValueError("Use a full image ID such as sha256:<64 hex digits>.")
    recorded = _pinned_check_image()
    if recorded == "unbuilt":
        raise ValueError(
            f"Record the built check image ID in {CHECK_PIN.name} before starting a Runner VM."
        )
    if recorded is not None and recorded != requested:
        raise ValueError(f"The check image ID does not match {CHECK_PIN.name}.")
    return requested


def sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def image_tags(archive: Path, wanted: dict[str, str]) -> dict[str, str]:
    """Map each lane to the one tag the archive gives its pinned image ID."""
    with tarfile.open(archive) as bundle:
        member = bundle.extractfile("manifest.json")
        if member is None:
            raise ValueError(f"{archive} is not a docker save archive.")
        manifest = json.load(member)
        oci_file = (
            bundle.extractfile("index.json")
            if "index.json" in bundle.getnames()
            else None
        )
        oci = json.load(oci_file).get("manifests", []) if oci_file else []
    tags: dict[str, str] = {}
    for lane, image_id in wanted.items():
        digest = image_id.split(":", 1)[1]
        refs = [
            tag
            for entry in manifest
            if Path(str(entry.get("Config", ""))).name.removesuffix(".json") == digest
            for tag in entry.get("RepoTags") or []
        ] or [
            str(
                a.get("io.containerd.image.name")
                or a.get("org.opencontainers.image.ref.name", "")
            ).removeprefix("docker.io/library/")
            for m in oci
            if m.get("digest") == image_id
            for a in (m.get("annotations") or {},)
        ]
        if len(refs) != 1 or not IMAGE_REF.fullmatch(refs[0]):
            raise ValueError(
                f"{archive} must hold {image_id} under exactly one name:tag."
            )
        tags[lane] = refs[0]
    return tags


def payload(target: Path, binary: Path, pin: dict[str, str]) -> None:
    """Pack the verified runner binary as a raw read-only drive."""
    if sha256(binary) != pin["sha256"]:
        raise ValueError(
            f"{binary} does not match forgejo-runner {pin['version']} in the catalog."
        )
    with tarfile.open(target, "w", format=tarfile.USTAR_FORMAT) as bundle:
        info = bundle.gettarinfo(str(binary), arcname="forgejo-runner")
        info.mode, info.uid, info.gid, info.uname, info.gname = 0o755, 0, 0, "", ""
        with binary.open("rb") as stream:
            bundle.addfile(info, stream)


def runner_config(
    forge_port: int, runner: dict[str, Any], tags: dict[str, str]
) -> dict[str, Any]:
    """forgejo-runner v13 config for one lane: one connection with one label.

    Each lane runs its own daemon because the job network is daemon-wide: the
    offline lane gets no network at all, the LAN lane a per-job bridge.
    """
    label = runner["label"]
    return {
        "log": {"level": "info", "job_level": "info"},
        "runner": {
            "file": f"{INSTALL}/{label}.state",
            "capacity": 1,
            "timeout": JOB_TIMEOUT,
            "shutdown_timeout": "30s",
            "envs": {},
            "env_file": "",
            "fetch_interval": "5s",
            "report_interval": "5s",
            "labels": [],
        },
        "cache": {"enabled": False},
        "container": {
            "network": "none" if label == "campo-offline" else "",
            "privileged": False,
            "options": JOB_OPTIONS,
            # Per-run named volume only (no host bind-mounts) for source -> offline -> publish.
            "valid_volumes": ["campo-check-*"],
            "docker_host": "-",
            "force_pull": False,
        },
        "server": {
            "connections": {
                label: {
                    "url": f"http://{MODEL_HOST}:{forge_port}",
                    "uuid": runner["uuid"],
                    "token_url": f"file:{INSTALL}/{label}.token",
                    "labels": [f"{label}:docker://{tags[label]}"],
                }
            }
        },
    }


def boot_script(pin: str, tags: dict[str, str], ids: dict[str, str]) -> str:
    """Verify the binary and images, then start the daemons; report on the console."""
    checks = "".join(
        f'[ "$(docker image inspect --format "{{{{.Id}}}}" {tags[lane]})" = "{ids[lane]}" ]'
        f' || fail "image {lane}"\n'
        for lane in actions.LABELS
    )
    daemons = " ".join(f"campo-runner@{lane}.service" for lane in actions.LABELS)
    return f"""#!/bin/sh
set -u
fail() {{ echo "campo-runner: failed $1" >/dev/ttyS0; exit 1; }}
install -d -m 0700 {INSTALL}
tar -xf /dev/vdc -C {INSTALL} forgejo-runner || fail binary
echo "{pin}  {INSTALL}/forgejo-runner" | sha256sum -c --quiet || fail binary
docker load -q -i /dev/vdd >/dev/null || fail images
{checks}systemctl enable --now {daemons} || fail daemon
echo "campo-runner: started" >/dev/ttyS0
"""


UNIT = f"""[Unit]
Description=Campo Forgejo Actions runner (%i)
After=docker.service network-online.target
Requires=docker.service

[Service]
ExecStart={INSTALL}/forgejo-runner -c {INSTALL}/%i.yml daemon
WorkingDirectory={INSTALL}
Environment=HOME={INSTALL}
Restart=on-failure
RestartSec=10
NoNewPrivileges=yes
PrivateTmp=yes

[Install]
WantedBy=multi-user.target
"""


def seed_config(
    forge_port: int,
    runners: list[dict[str, Any]],
    images: dict[str, dict[str, str]],
    pin: str,
    proxy: dict[str, Any] | None,
) -> dict[str, Any]:
    """The Runner VM's whole configuration. images holds lane tags and IDs."""
    tags, ids = images["tags"], images["ids"]
    files = [
        {
            "path": f"{INSTALL}/{r['label']}.{ext}",
            "permissions": "0600",
            "content": body,
        }
        for r in runners
        for ext, body in (
            ("yml", json.dumps(runner_config(forge_port, r, tags), indent=2)),
            ("token", r["token"]),
        )
    ] + [
        {
            "path": "/etc/systemd/system/campo-runner@.service",
            "permissions": "0644",
            "content": UNIT,
        },
        {
            "path": "/usr/local/sbin/campo-runner-boot",
            "permissions": "0700",
            "content": boot_script(pin, tags, ids),
        },
    ]
    commands = [
        ["systemctl", "enable", "--now", "docker.service"],
        ["/usr/local/sbin/campo-runner-boot"],
    ]
    if proxy:
        files.append(
            {
                "path": "/usr/local/share/ca-certificates/campo-packages.crt",
                "permissions": "0644",
                "content": proxy["ca"],
            }
        )
        commands.insert(0, ["update-ca-certificates"])
    # No users, no SSH keys: the seed and destroy/recreate are the only controls.
    return {
        "disable_root": True,
        "ssh_pwauth": False,
        "ssh_deletekeys": True,
        "write_files": files,
        "runcmd": commands,
    }


def enroll(lab: "Sandbox", request: dict[str, Any]) -> dict[str, Any]:
    config = lab.read()
    output = lab.guest(
        *entrypoint(lab.source(config), "runner_enroll"),
        capture=True,
        data=json.dumps(request | {"port": config["ports"]["forgejo"]}).encode(),
    )
    result: dict[str, Any] = json.loads(output)
    return result


def operation(lab: "Sandbox", alias: str) -> str:
    record = lab.repository_state / (actions_alias(alias) + ".json")
    if not record.is_file() or not json.loads(record.read_text()).get("ready"):
        raise ValueError(
            f"Import {alias} into this sandbox before starting its Runner."
        )
    return str(json.loads(record.read_text())["operation"])


def actions_alias(alias: str) -> str:
    if not actions.ALIAS.fullmatch(alias):
        raise ValueError("Repository names use lowercase letters, digits and hyphens.")
    return alias


def create(lab: "Sandbox", args: argparse.Namespace) -> None:
    testenv.require_kvm("Runner VMs")
    if lab.instance_status() != "Running":
        raise RuntimeError("Start the Campo sandbox before starting a Runner VM.")
    config = lab.read()
    alias = actions_alias(args.repository)
    if alias not in (config.get("actions") or {}).get("repositories", []):
        raise ValueError(
            f"Add {alias} to actions.repositories and run update before starting a Runner."
        )
    size = (config.get("actions") or {}).get("runner", actions.DEFAULT_RUNNER)
    pin = runner_pin()
    # Base image FROM digest is pinned in qualification/ci/forgejo-runner.Dockerfile;
    # built locally per host (no catalog pin) and verified by --base-image-id at boot.
    # A wrong base image could break source/publish or expose LAN tokens.
    ids = {
        "campo-offline": check_image_id(args.check_image_id),
        "campo-lan": args.base_image_id,
    }
    if not IMAGE_ID.fullmatch(ids["campo-lan"]):
        raise ValueError("Use a full runner base image ID such as sha256:<64 hex>.")
    images, proxy = (
        args.images.resolve(strict=True),
        packages.request(config.get("packages")),
    )
    tags = image_tags(images, ids)
    if not Path("/usr/bin/nc").is_file():
        raise RuntimeError("Install netcat-openbsd on the host to relay Forgejo.")
    target = directory(lab)
    if target.exists():  # Stateless: always replace the VM and its registrations.
        testenv.remove(target)
    target.mkdir(parents=True, mode=0o700)
    instance = token_hex(4)
    request = {"alias": alias, "operation": operation(lab, alias), "instance": instance}
    try:
        payload(target / "runner.tar", args.runner_binary.resolve(strict=True), pin)
        base = testenv.prepare_disk(target, args.disk, DISK_MAX_GIB)
        registered = enroll(lab, request | {"action": "enroll"})["runners"]
        forge_port = int(config["ports"]["forgejo"])
        seed = seed_config(
            forge_port, registered, {"tags": tags, "ids": ids}, pin["sha256"], proxy
        )
        testenv.write_seed(target, f"runner-{instance}", seed, role="runner")
        settings.atomic_json(
            target / "environment.json",
            {
                "id": token_hex(16),
                "role": "runner",
                "instance": instance,
                "repository": alias,
                "base": base,
                "runner": pin["version"],
                "runner_sha256": pin["sha256"],
                "images": ids,
                "tags": tags,
            },
        )
        package_port = int(proxy["port"]) if proxy is not None else None
        testenv.start_qemu(
            target,
            testenv.network(None, package_port, forge_port),
            cpus=int(size["cpus"]),
            memory_gib=int(size["memory_gib"]),
            drives=(
                "if=virtio,format=raw,readonly=on,file=runner.tar",
                f"if=virtio,format=raw,readonly=on,file={images}",
            ),
        )
        wait_ready(lab, target, request)
    except (OSError, RuntimeError, ValueError, KeyError, subprocess.SubprocessError):
        print(
            f"Runner VM setup stopped. See {target}; use runner destroy to clean up.",
            file=sys.stderr,
        )
        raise
    print(f"Runner VM online for {alias}: {', '.join(actions.LABELS)}.")


def wait_ready(lab: "Sandbox", target: Path, request: dict[str, Any]) -> None:
    deadline = time.monotonic() + READY_TIMEOUT
    while time.monotonic() < deadline:
        if testenv.service_state(target, "ActiveState") != "active":
            break
        if enroll(lab, request | {"action": "status"})["ready"]:
            return
        time.sleep(10)
    raise RuntimeError(
        "The Runner VM did not come online. Check journalctl --user -u "
        f"{testenv.unit(target)} for campo-runner lines."
    )


def record(target: Path) -> dict[str, Any]:
    value: dict[str, Any] = json.loads((target / "environment.json").read_text())
    return value


def stale(saved: dict[str, Any]) -> list[str]:
    """Pins that changed since this VM was created; any change means recreate."""
    reasons = []
    pin = runner_pin()
    if saved.get("runner_sha256") != pin["sha256"]:
        reasons.append(f"forgejo-runner pin is now {pin['version']}")
    pinned = _pinned_check_image()
    if pinned is not None and pinned != saved.get("images", {}).get("campo-offline"):
        reasons.append("the check image pin changed")
    return reasons


def status(lab: "Sandbox", target: Path) -> None:
    saved = record(target)
    running = testenv.service_state(target, "ActiveState") == "active"
    print(f"Runner VM for {saved['repository']}: {'Running' if running else 'Stopped'}")
    if lab.instance_status() == "Running":
        alias = saved["repository"]
        req = {
            "action": "status",
            "alias": alias,
            "operation": operation(lab, alias),
            "instance": saved["instance"],
        }
        result = enroll(lab, req)
        for row in result["runners"]:
            print(f"  {row['name']}: {row['status']} {' '.join(row['labels'])}")
        print("Registrations: " + ("ready" if result["ready"] else "not ready"))
    for reason in stale(saved):
        print(f"Recreate the Runner VM: {reason}.")


def destroy(lab: "Sandbox", target: Path | None, withdraw: bool) -> None:
    """Stop the VM first, then delete its registrations so no runner lingers."""
    alias = record(target)["repository"] if target and target.exists() else None
    if target is not None and target.exists():
        testenv.remove(target)
    if alias is not None and lab.instance_status() == "Running":
        act = "withdraw" if withdraw else "unregister"
        enroll(
            lab,
            {
                "action": act,
                "alias": alias,
                "operation": operation(lab, alias),
                "instance": "00000000",
            },
        )


def exists(lab: "Sandbox") -> bool:
    return (
        lab.state.is_file()
        and bool(lab.read().get("instance_id"))
        and directory(lab).is_dir()
    )


def dispatch(lab: "Sandbox", args: argparse.Namespace) -> None:
    target = directory(lab)
    if args.runner_action == "create":
        create(lab, args)
    elif not target.is_dir():
        raise ValueError("This sandbox has no Runner VM.")
    elif args.runner_action == "status":
        status(lab, target)
    else:
        destroy(lab, target, args.withdraw)
        print("Runner VM destroyed and its registrations deleted.")
