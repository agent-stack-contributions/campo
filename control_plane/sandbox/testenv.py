"""Run a project test VM with host-enforced networking."""

import argparse
import hashlib
import json
import os
import platform
import re
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from control_plane.common.model_routes import HOST as MODEL_HOST
from control_plane.sandbox import packages, settings
from control_plane.sandbox.release import entrypoint
from control_plane.sandbox.testenv_network import test_ports

if TYPE_CHECKING:
    from control_plane.sandbox.cli import Sandbox

GUEST_USER = "tester"
EFI = Path("/usr/share/OVMF")
MIN_TEST_SSH_PORT = 1024
MAX_TCP_PORT = 65535
SSH_KEY_REQUIRED_FIELDS = (
    2  # OpenSSH's key type and encoded key. The comment is optional.
)
# Both roles share this QEMU path. The test role keeps its historical size; the
# runner role is smaller (actions.runner bounds) and never exceeds it.
ROLES = ("test", "runner")
TEST_CPUS = 3
TEST_MEMORY_GIB = 8
MEMORY_OVERHEAD_GIB = 2  # QEMU, I/O workers and relays above guest RAM


def arguments(parser: argparse.ArgumentParser) -> None:
    actions = parser.add_subparsers(dest="test_action", required=True)
    for action, help_text in (
        ("start", "Start a disposable test VM and admit project SSH keys"),
        ("status", "Show the SSH endpoint and its host key"),
        ("destroy", "Revoke access and remove the test disk"),
    ):
        sub = actions.add_parser(action, help=help_text)
        sub.add_argument("name", help="Campo sandbox")
        sub.add_argument("environment", help="Name for this test environment")
        if action == "start":
            sub.add_argument("disk", type=Path, help="Sealed Campo prepared disk")
            sub.add_argument(
                "--key",
                action="append",
                required=True,
                type=Path,
                help="Participant's SSH public key file (repeatable)",
            )
            sub.add_argument(
                "--port",
                required=True,
                type=int,
                help="Dedicated test SSH port outside the host ephemeral range",
            )
        if action == "destroy":
            sub.add_argument("--yes", action="store_true", help="Confirm data deletion")


def run(directory: Path, *args: str, capture: bool = False) -> str:
    return (
        subprocess.run(  # noqa: S603 -- fixed tools and arguments, no shell
            args,
            cwd=directory,
            check=True,
            stdout=subprocess.PIPE if capture else None,
            text=True,
            timeout=180,
        ).stdout
        or ""
    )


def parent_directory(lab: "Sandbox") -> Path:
    return lab.state.with_suffix(f".{lab.read()['instance_id']}.tests")


def port_check(port: int) -> None:
    low, high = map(
        int, Path("/proc/sys/net/ipv4/ip_local_port_range").read_text().split()
    )
    # Keep test forwarding clear of system ports and ports the kernel picks for clients.
    if not MIN_TEST_SSH_PORT <= port <= MAX_TCP_PORT or low <= port <= high:
        raise ValueError(
            f"Choose a dedicated SSH port from {MIN_TEST_SSH_PORT} to {MAX_TCP_PORT} "
            f"outside {low} to {high}."
        )


def public_key(path: Path) -> str:
    fields = path.read_text().split()
    if len(fields) < SSH_KEY_REQUIRED_FIELDS or not re.fullmatch(
        r"[a-z0-9@._+-]+", fields[0]
    ):
        raise ValueError(f"Expected an OpenSSH public key in {path}.")
    if not re.fullmatch(r"[A-Za-z0-9+/]+={0,2}", fields[1]):
        raise ValueError(f"Expected an OpenSSH public key in {path}.")
    return " ".join(fields[:SSH_KEY_REQUIRED_FIELDS])


def seal_digest(disk: Path) -> str:
    digest = disk.with_suffix(disk.suffix + ".sha256").read_text().split()[0]
    with disk.open("rb") as stream:
        actual = hashlib.file_digest(stream, "sha256").hexdigest()
    if actual != digest:
        raise ValueError("The prepared disk does not match its SHA-256 file.")
    return actual


def seed_config(
    keys: list[str], host_key: Path, proxy: dict[str, Any] | None
) -> dict[str, Any]:
    files = [
        {
            "path": "/etc/ssh/sshd_config.d/01-campo-test.conf",
            "permissions": "0644",
            "content": "PasswordAuthentication no\nPermitRootLogin no\nAllowUsers tester\n",
        }
    ]
    commands: list[list[str]] = [["systemctl", "enable", "--now", "docker.service"]]
    if proxy:
        files += [
            {
                "path": "/usr/local/share/ca-certificates/campo-packages.crt",
                "permissions": "0644",
                "content": proxy["ca"],
            },
            {
                "path": "/etc/profile.d/campo-packages.sh",
                "permissions": "0644",
                "content": package_script(proxy),
            },
        ]
        commands.insert(0, ["update-ca-certificates"])
    return {
        "users": [
            {
                "name": GUEST_USER,
                "shell": "/bin/bash",
                "groups": ["docker"],
                "lock_passwd": True,
                "ssh_authorized_keys": keys,
            }
        ],
        "ssh_deletekeys": True,
        "ssh_keys": {
            "ed25519_private": host_key.read_text(),
            "ed25519_public": host_key.with_suffix(".pub").read_text(),
        },
        "ssh_pwauth": False,
        "write_files": files,
        "runcmd": commands,
    }


def package_script(proxy: dict[str, Any]) -> str:
    from shlex import quote

    return "".join(
        f"export {name}={quote(value.replace(packages.TARGET + '/ca.pem', str(packages.SYSTEM_CA_BUNDLE)))}\n"
        for name, value in packages.client_environment(proxy).items()
    )


def seed(
    directory: Path, name: str, keys: list[str], proxy: dict[str, Any] | None
) -> None:
    for label in ("probe", "host"):
        run(directory, "ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", label)
    host_key = directory / "host"
    probe = public_key(directory / "probe.pub")
    write_seed(directory, name, seed_config([*keys, probe], host_key, proxy))
    (directory / "host").unlink()


def write_seed(
    directory: Path, name: str, config: dict[str, Any], role: str = "test"
) -> None:
    """Write the cloud-init seed, the only control channel into a role's VM."""
    (directory / "user-data").write_text("#cloud-config\n" + json.dumps(config))
    (directory / "meta-data").write_text(
        f"instance-id: campo-{role}-{uuid4().hex}\nlocal-hostname: {name}\n"
    )
    run(directory, "cloud-localds", "cloud.img", "user-data", "meta-data")
    for item in ("user-data", "meta-data"):
        (directory / item).unlink()


def network(
    port: int | None, package_port: int | None, forge_port: int | None = None
) -> str:
    """Build the restricted slirp NIC: only the listed host loopback ports.

    The test role forwards SSH in. The runner role has no inbound path and gets
    one relay to Forgejo's host loopback port instead.
    """
    nic = (
        "user,model=virtio-net-pci,restrict=on,ipv6=off,"
        "net=192.168.5.0/24,host=192.168.5.254"
    )
    if port is not None:
        nic += f",hostfwd=tcp:127.0.0.1:{port}-192.168.5.15:22"
    for relay in (package_port, forge_port):
        if relay is not None:
            nic += f",guestfwd=tcp:{MODEL_HOST}:{relay}-cmd:/usr/bin/nc -w 15 127.0.0.1 {relay}"
    return nic


def start_qemu(
    directory: Path,
    nic: str,
    *,
    cpus: int = TEST_CPUS,
    memory_gib: int = TEST_MEMORY_GIB,
    drives: tuple[str, ...] = (),
) -> None:
    """Start a role's VM under the shared sealing, sandbox and systemd limits."""
    if not 1 <= cpus <= TEST_CPUS or not 1 <= memory_gib <= TEST_MEMORY_GIB:
        raise ValueError("VM size exceeds the shared test VM budget.")
    # libslirp launches the fixed relay in its own session. QEMU groups setsid
    # with privilege changes. The service and relay retain NoNewPrivileges.
    relay = "allow" if "guestfwd=" in nic else "deny"
    run(
        directory,
        "systemd-run",
        "--user",
        "--collect",
        "--quiet",
        f"--unit={unit(directory)}",
        f"--working-directory={directory}",
        "--property=Type=exec",
        "--property=UMask=0077",
        # QEMU I/O workers and package relays share the systemd task budget.
        # With 64 tasks allowed, QEMU aborted during a package install after a
        # thread creation error. A follow-up test with concurrent downloads and
        # disk writes peaked at 43 tasks. Leave room for larger bursts and rerun
        # that workload before lowering this limit or the I/O worker cap below.
        "--property=TasksMax=256",
        f"--property=MemoryMax={memory_gib + MEMORY_OVERHEAD_GIB}G",
        "--property=NoNewPrivileges=yes",
        "--property=StandardOutput=journal",
        "--property=StandardError=inherit",
        "--property=LogRateLimitIntervalSec=30s",
        "--property=LogRateLimitBurst=200",
        "qemu-system-x86_64",
        # Bound the I/O pool so it leaves room for per-connection package relays.
        "-object",
        "main-loop,id=main,thread-pool-max=16",
        "-nodefaults",
        "-display",
        "none",
        "-machine",
        "q35,accel=kvm",
        "-cpu",
        "host",
        "-smp",
        str(cpus),
        "-m",
        f"{memory_gib}G",
        "-sandbox",
        f"on,obsolete=deny,elevateprivileges={relay},spawn={relay},resourcecontrol=deny",
        "-drive",
        f"if=pflash,format=raw,readonly=on,file={EFI}/OVMF_CODE_4M.fd",
        "-drive",
        "if=pflash,format=raw,file=efi.fd",
        "-drive",
        "if=virtio,format=qcow2,file=disk.qcow2",
        "-drive",
        "if=virtio,format=raw,readonly=on,file=cloud.img",
        *(item for drive in drives for item in ("-drive", drive)),
        "-serial",
        "stdio",
        "-nic",
        nic,
    )


def wait_for_ssh(directory: Path, port: int) -> None:
    host = public_key(directory / "host.pub")
    (directory / "known_hosts").write_text(f"[127.0.0.1]:{port} {host}\n")
    for _ in range(60):
        with socket.socket() as connection:
            connection.settimeout(1)
            if connection.connect_ex(("127.0.0.1", port)) == 0:
                try:
                    if connection.recv(1024).startswith(b"SSH-"):
                        break
                except TimeoutError:
                    pass
        time.sleep(2)
    else:
        raise RuntimeError(
            f"No test VM SSH banner. Check journalctl --user -u {unit(directory)}."
        )
    run(
        directory,
        "ssh",
        "-F",
        "/dev/null",
        "-o",
        "BatchMode=yes",
        "-o",
        "ConnectTimeout=5",
        "-o",
        "StrictHostKeyChecking=yes",
        "-o",
        "UserKnownHostsFile=known_hosts",
        "-o",
        "IdentitiesOnly=yes",
        "-i",
        "probe",
        "-p",
        str(port),
        f"{GUEST_USER}@127.0.0.1",
        "cloud-init status --wait && docker info --format '{{.ServerVersion}}'",
    )
    (directory / "probe").unlink()
    (directory / "probe.pub").unlink()


def unit(directory: Path) -> str:
    record = json.loads((directory / "environment.json").read_text())
    identity, role = record["id"], record.get("role", "test")
    if not re.fullmatch(r"[a-f0-9]{32}", identity) or role not in ROLES:
        raise ValueError("Invalid test VM service identity.")
    return f"campo-{role}-{identity}.service"


def service_state(directory: Path, property_: str) -> str:
    return run(
        directory,
        "systemctl",
        "--user",
        "show",
        "--value",
        "--property",
        property_,
        unit(directory),
        capture=True,
    ).strip()


def route(lab: "Sandbox", desired: list[int]) -> None:
    lab.guest(
        *entrypoint(lab.source(lab.read()), "testenv_network"),
        data=json.dumps(desired).encode(),
    )


def admission(directory: Path, *, without: Path | None = None) -> list[int]:
    return sorted(
        json.loads(item.read_text())["port"]
        for item in directory.glob("*/environment.json")
        if item.parent != without
    )


def claimed_elsewhere(lab: "Sandbox", port: int) -> None:
    """Refuse a test SSH port that another sandbox's test VM already uses."""
    own = parent_directory(lab)
    for item in lab.state.parent.glob("campo-*.tests/*/environment.json"):
        if item.parent.parent != own and json.loads(item.read_text())["port"] == port:
            raise ValueError(
                f"Test SSH port {port} belongs to another sandbox's test VM."
            )


def prepare(
    directory: Path, args: argparse.Namespace, proxy: dict[str, Any] | None
) -> None:
    digest = prepare_disk(directory, args.disk)
    seed(directory, args.environment, [public_key(path) for path in args.key], proxy)
    settings.atomic_json(
        directory / "environment.json",
        {"port": args.port, "base": digest, "id": uuid4().hex},
    )


def prepare_disk(directory: Path, sealed: Path, max_gib: int | None = None) -> str:
    """Overlay a verified sealed disk and fresh EFI variables; return its digest."""
    disk = sealed.resolve(strict=True)
    digest = seal_digest(disk)
    disk_info = json.loads(
        run(directory, "qemu-img", "info", "--output=json", str(disk), capture=True)
    )
    if disk_info["format"] != "qcow2" or "backing-filename" in disk_info:
        raise ValueError("Use a standalone sealed Campo qcow2 disk.")
    if max_gib is not None and int(disk_info["virtual-size"]) > max_gib * 2**30:
        raise ValueError(f"Use a sealed disk of at most {max_gib} GiB for this VM.")
    run(
        directory,
        "qemu-img",
        "create",
        "-q",
        "-f",
        "qcow2",
        "-F",
        "qcow2",
        "-b",
        str(disk),
        "disk.qcow2",
    )
    shutil.copyfile(EFI / "OVMF_VARS_4M.fd", directory / "efi.fd")
    return digest


def create(lab: "Sandbox", directory: Path, args: argparse.Namespace) -> None:
    require_kvm("Test VMs")
    port_check(args.port)
    claimed_elsewhere(lab, args.port)
    if lab.instance_status() != "Running":
        raise RuntimeError("Start the Campo sandbox before starting a test VM.")
    lab.guest(*entrypoint(lab.source(lab.read()), "check", "testenv_network"))
    ports = test_ports([*admission(directory.parent), args.port])
    proxy = packages.request(lab.read().get("packages"))
    if proxy and not Path("/usr/bin/nc").is_file():
        raise RuntimeError(
            "Install netcat-openbsd on the host to forward shared packages."
        )
    directory.mkdir(parents=True, mode=0o700)
    try:
        prepare(directory, args, proxy)
        package_port = int(proxy["port"]) if proxy is not None else None
        start_qemu(directory, network(args.port, package_port))
        wait_for_ssh(directory, args.port)
        route(lab, ports)
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
        print(
            f"Test VM setup stopped. See {directory}; use test destroy to clean up.",
            file=sys.stderr,
        )
        raise


def require_kvm(what: str) -> None:
    if (
        sys.platform != "linux"
        or platform.machine() != "x86_64"
        or not os.access("/dev/kvm", os.R_OK | os.W_OK)
    ):
        raise RuntimeError(f"{what} require an x86-64 Linux host with KVM and QEMU.")


def info(directory: Path) -> None:
    port = json.loads((directory / "environment.json").read_text())["port"]
    host = public_key(directory / "host.pub")
    running = service_state(directory, "ActiveState") == "active"
    print(f"{directory.name}: {'Running' if running else 'Stopped'}")
    print(f"From this sandbox: ssh -a -p {port} {GUEST_USER}@{MODEL_HOST}")
    print(f"Host key for known_hosts: [{MODEL_HOST}]:{port} {host}")


def destroy(lab: "Sandbox", directory: Path) -> None:
    if (directory / "environment.json").exists():
        route(lab, admission(directory.parent, without=directory))
    remove(directory)


def remove(directory: Path) -> None:
    """Stop a role's VM unit if it is loaded, then delete its directory."""
    if (directory / "environment.json").exists():
        if service_state(directory, "LoadState") != "not-found":
            run(directory, "systemctl", "--user", "stop", unit(directory))
    shutil.rmtree(directory)


def dispatch(lab: "Sandbox", args: argparse.Namespace) -> None:
    from control_plane.sandbox.cli import SANDBOX_NAME

    if not re.fullmatch(SANDBOX_NAME, args.environment):
        raise ValueError(
            "Use a test environment name with 1 to 16 lowercase letters, digits or hyphens."
        )
    directory = parent_directory(lab) / args.environment
    if args.test_action == "start":
        if directory.exists():
            raise ValueError(
                "This test environment already exists. Use status or destroy."
            )
        create(lab, directory, args)
        info(directory)
    elif not directory.is_dir():
        raise ValueError("No matching test environment.")
    elif args.test_action == "status":
        info(directory)
    elif (
        args.yes or input(f"Delete {args.environment} and its test disk? [y/N] ") == "y"
    ):
        destroy(lab, directory)
