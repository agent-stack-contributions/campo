"""The A1 Runner VM: one stateless Forgejo Actions runner beside a sandbox.

Reuses testenv.py's sealed-disk, cloud-init and QEMU path with no inbound SSH and
one slirp relay to Forgejo (plus the package proxy when configured). The runner's
Docker daemon is the VM's own, isolated from Campo's worker containers.
"""

import argparse
import json
import subprocess
import sys
import time
from pathlib import Path
from secrets import token_hex
from typing import TYPE_CHECKING, Any

from control_plane.common.model_routes import HOST as MODEL_HOST
from control_plane.sandbox import actions, packages, runner_pins, settings, testenv
from control_plane.sandbox.release import entrypoint
from control_plane.sandbox.runner_pins import (
    CHECK_PIN as CHECK_PIN,
)
from control_plane.sandbox.runner_pins import (
    IMAGE_ID as IMAGE_ID,
)
from control_plane.sandbox.runner_pins import (
    image_tags as image_tags,
)
from control_plane.sandbox.runner_pins import (
    payload as payload,
)
from control_plane.sandbox.runner_pins import (
    runner_pin as runner_pin,
)
from control_plane.systemd import ServiceSpec, render_service

if TYPE_CHECKING:
    from control_plane.sandbox.cli import Sandbox

# Matches the 64 GiB sparse sealed disk from `campo sandbox test prepare` (CoW overlay).
DISK_MAX_GIB = 64
READY_TIMEOUT = 600
INSTALL = "/opt/campo-runner"
PACKAGES_CA = "CAMPO_PACKAGES_CA"
# The runner timeout must stay at least twice the measured campo-check time.
JOB_TIMEOUT = "1h"
# Anonymous volumes (not tmpfs): Docker CopyToContainer writes /var/run/act scripts.
# Offline execute runs as USER 65534; LAN source/publish start as root and drop to
# 65534 via setpriv (SETUID/SETGID). CHOWN is omitted so jobs stay least-privilege;
# the runner's chown /workspace warning is non-fatal (retest execute + publish if changed).
# Docker's --tmpfs defaults to noexec; pass exec so hermetic test suites and campo-check
# can execute temporary stub scripts under /tmp while nosuid, nodev, --read-only,
# --cap-drop=ALL, --security-opt=no-new-privileges and --pids-limit=512 stay intact.
# --init reaps the background processes that tests leave behind. The runner starts a job
# with `tail` as its first process, which never does, so they added up to the limit and
# the last tests failed because nothing could start. With it, the full check peaked at 135.
JOB_OPTIONS = (
    "--init --read-only --tmpfs=/tmp:rw,exec,nosuid,nodev,size=1g -v /run/act -v /workspace "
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


def _pinned_check_image() -> str | None:
    """The catalog's check image ID, or None when the pin is not recorded yet."""
    return runner_pins.pinned_check_image(CHECK_PIN)


def check_image_id(requested: str) -> str:
    """Return the check image ID; a recorded catalog pin must match it."""
    return runner_pins.check_image_id(requested, CHECK_PIN)


def registry_environment(proxy: dict[str, Any] | None) -> dict[str, str]:
    """Where the network lane downloads a project's locked packages.

    The VM reaches only Forgejo and the package proxy, so without these settings pip
    and npm would try the public registries and time out. The certificate travels as
    text because jobs get no host mounts; the project workflow writes it to a file.
    """
    if proxy is None:
        return {}
    client = packages.client_environment(proxy)
    return {
        "PIP_INDEX_URL": client["PIP_INDEX_URL"],
        "npm_config_registry": client["npm_config_registry"],
        PACKAGES_CA: proxy["ca"],
    }


def runner_config(
    forge_port: int,
    runner: dict[str, Any],
    tags: dict[str, str],
    docs: bool = True,
    proxy: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """forgejo-runner v13 config for one lane: one connection with one label.

    Each lane runs its own daemon because the job network is daemon-wide: the
    offline lane gets no network at all, the LAN lane a per-job bridge.
    """
    label = runner["label"]
    registries = registry_environment(proxy) if label == "campo-lan" else {}
    return {
        "log": {"level": "info", "job_level": "info"},
        "runner": {
            "file": f"{INSTALL}/{label}.state",
            "capacity": 1,
            "timeout": JOB_TIMEOUT,
            "shutdown_timeout": "30s",
            "envs": {actions.DOCS_SWITCH: "on" if docs else "off"} | registries,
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


UNIT = render_service(
    ServiceSpec(
        description="Campo Forgejo Actions runner (%i)",
        service_type=None,
        after=("docker.service", "network-online.target"),
        requires=("docker.service",),
        exec_start=f"{INSTALL}/forgejo-runner -c {INSTALL}/%i.yml daemon",
        working_directory=INSTALL,
        environment=(("HOME", INSTALL),),
        restart="on-failure",
        restart_sec=10,
        no_new_privileges="yes",
        private_tmp="yes",
        wanted_by="multi-user.target",
    )
)


def seed_config(
    forge_port: int,
    runners: list[dict[str, Any]],
    images: dict[str, Any],
    pin: str,
    proxy: dict[str, Any] | None,
) -> dict[str, Any]:
    """The Runner VM's whole configuration: images has lane tags, IDs and "docs"."""
    tags, ids, docs = images["tags"], images["ids"], images.get("docs", True)
    files = [
        {
            "path": f"{INSTALL}/{r['label']}.{ext}",
            "permissions": "0600",
            "content": body,
        }
        for r in runners
        for ext, body in (
            (
                "yml",
                json.dumps(runner_config(forge_port, r, tags, docs, proxy), indent=2),
            ),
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
    value = json.loads(record.read_text()) if record.is_file() else {}
    if not isinstance(value, dict):
        raise ValueError(f"The repository record {record} is invalid.")
    if not value.get("ready"):
        raise ValueError(
            f"Import {alias} into this sandbox before starting its Runner."
        )
    return str(value["operation"])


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
    images, proxy, docs = (
        args.images.resolve(strict=True),
        packages.request(config.get("packages")),
        actions.docs_check(config.get("actions")),
    )
    tags = image_tags(images, ids)
    lanes = {"tags": tags, "ids": ids, "docs": docs}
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
        seed = seed_config(forge_port, registered, lanes, pin["sha256"], proxy)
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
        trigger_initial_check(lab, request)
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


def trigger_initial_check(lab: "Sandbox", request: dict[str, Any]) -> None:
    """Start one default-branch check run on the head of main.

    A freshly imported repository has no check status on ``main``, so the merge
    timer waits out its whole window after import. One dispatch of the
    default-branch workflow closes that window without a push. The dispatch is
    best-effort: if Forgejo refuses it, the Runner is still up, the failure is
    printed, and the lead can re-run the check from the workflow itself.
    """
    try:
        enroll(lab, request | {"action": "dispatch"})
    except (
        OSError,
        RuntimeError,
        ValueError,
        KeyError,
        subprocess.SubprocessError,
    ) as error:
        print(
            f"Could not start the initial check on main: {error}. "
            "Run the check workflow from the repository to start it.",
            file=sys.stderr,
        )


def recorded_setup(lab: "Sandbox") -> dict[str, Any] | None:
    """The Runner VM's recorded setup, or None when no Runner VM was created.

    `runner create` writes environment.json beside the VM: the image IDs and
    tags its boot script verified. Doctor reads this to find the Runner
    without CAMPO_RUNNER_DOCKER_HOST; the VM has no inbound Docker path.
    """
    try:
        target = directory(lab)
    except (KeyError, OSError):
        return None
    record_path = target / "environment.json"
    if not record_path.is_file():
        return None
    try:
        value = json.loads(record_path.read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(value, dict) or value.get("role") != "runner":
        return None
    return value


def doctor_request(lab: "Sandbox") -> dict[str, Any] | None:
    """The recorded Runner setup for `campo sandbox doctor`, or None.

    Only the image IDs and tags doctor needs are forwarded; `running` stays
    None when the VM unit cannot be read, so an unreadable unit never fails
    the check on its own.
    """
    record = recorded_setup(lab)
    if record is None:
        return None
    running: bool | None = None
    try:
        running = testenv.service_state(directory(lab), "ActiveState") == "active"
    except (OSError, subprocess.CalledProcessError, ValueError, KeyError):
        running = None
    return {
        "record": {"images": record.get("images"), "tags": record.get("tags")},
        "running": running,
    }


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
