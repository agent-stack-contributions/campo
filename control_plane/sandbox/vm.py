"""Manage a named Campo-owned Lima guest from the release checkout."""

import errno
import json
import os
import re
import shlex
import shutil
import socket
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import uuid4

from control_plane.sandbox import install_time, settings, state, vault
from control_plane.sandbox.host_command import COMMAND_TIMEOUT, execute
from control_plane.sandbox.host_command import command as command
from control_plane.sandbox.preflight import FIRST_BOOT_FREE
from control_plane.sandbox.release import GUEST, ROOT, revision_directory
from control_plane.sandbox.update_idle import run_guest

REPO = ROOT
SANDBOX_NAME = r"[a-z][a-z0-9-]{0,15}"
# Give routine agent jobs time to finish without making a planned halt unbounded.
DEFAULT_DRAIN_TIMEOUT = 600
# A restore cancels live runs and waits at most this long for them to stop.
# Raising this only delays the restore: the guest is powered off and the
# snapshot applied regardless once the wait expires, so extra seconds buy
# at most a longer graceful shutdown for runs poweroff would kill anyway.
# shutdown_for_restore passes the host Lima timeout explicitly as this
# wait plus RESTORE_CANCEL_HOST_MARGIN_SECONDS (sign-in shell and Docker
# discovery before the guest deadline starts), so the guest deadline --
# not the 2700s COMMAND_TIMEOUT default -- bounds the cancel step.
# Before changing it, test that a stuck run still waits the full new
# value and then returns (tests/test_sandbox_restore_cancel.py), that a
# failed cancel POST is retried, and that shutdown_for_restore still
# powers off and passes the new value and host timeout through.
RESTORE_CANCEL_WAIT_SECONDS = 60
# Margin over RESTORE_CANCEL_WAIT_SECONDS for the sign-in shell and
# Docker discovery that run before the guest cancel deadline starts.
RESTORE_CANCEL_HOST_MARGIN_SECONDS = 30
# Keep the requested wait within the outer Lima command's execution timeout.
MAX_DRAIN_TIMEOUT = 2200


@dataclass(frozen=True)
class DrainOptions:
    timeout: int = DEFAULT_DRAIN_TIMEOUT
    force: bool = False


def instance_statuses(lima: str) -> dict[str, str]:
    return parse_statuses(command([lima, "list", "--json"], capture=True))


def parse_statuses(output: bytes) -> dict[str, str]:
    return {
        str(r["name"]): str(r["status"]) for r in map(json.loads, output.splitlines())
    }


def list_sandboxes(home: Path, lima: str | None) -> None:
    saved: dict[str, bool] = {}
    for record in home.glob("campo-*.json"):
        match = re.fullmatch(rf"campo-({SANDBOX_NAME})(\.pending)?\.json", record.name)
        if match and record.is_file():
            saved[match[1]] = bool(match[2]) or saved.get(match[1], False)
    if not saved:
        print("No sandboxes found.")
        return
    statuses = instance_statuses(lima) if lima else {}
    unknown = "VM not created" if lima else "VM status unavailable"
    for name, pending in sorted(saved.items()):
        status = statuses.get(f"campo-{name}", unknown)
        print(f"{name}: {status}" + (" (unfinished apply)" if pending else ""))


def ports(taken: frozenset[int] = frozenset()) -> dict[str, int]:
    # Hold every probe open so the kernel cannot hand back a skipped port.
    reserved: list[socket.socket] = []
    chosen: list[int] = []
    try:
        while len(chosen) < 3:
            # Because every bound socket stays open in `reserved`, the kernel cannot
            # reuse a port we already tried. In the worst case we hit every port in
            # `taken` once before finding 3 free ones, so 3 + len(taken) probes always
            # suffice; recheck this bound if probes are ever closed early or the
            # number of services changes from 3.
            if len(reserved) >= 3 + len(taken):
                raise RuntimeError("Could not find free loopback ports.")
            sock = socket.socket()
            reserved.append(sock)
            sock.bind(("127.0.0.1", 0))
            if sock.getsockname()[1] not in taken:
                chosen.append(sock.getsockname()[1])
        return dict(zip(("paperclip", "zulip", "forgejo"), chosen, strict=True))
    finally:
        for sock in reserved:
            sock.close()


def claimed_ports(home: Path, name: str) -> frozenset[int]:
    """Loopback ports saved by other sandboxes, including stopped ones."""
    taken: set[int] = set()
    for record in home.glob("campo-*.json"):
        match = re.fullmatch(rf"(campo-{SANDBOX_NAME})(\.pending)?\.json", record.name)
        if match is None or match[1] == name or not record.is_file():
            continue
        saved = json.loads(record.read_text())
        if match[2]:
            saved = saved.get("target", {})
        taken.update(int(port) for port in saved.get("ports", {}).values())
    return frozenset(taken)


def port_conflict(service: str, port: int) -> RuntimeError:
    return RuntimeError(
        f"{service} host port 127.0.0.1:{port} is in use. "
        "Free the port or use a new sandbox name."
    )


def require_free_ports(bindings: dict[str, int]) -> None:
    for service, port in bindings.items():
        with socket.socket() as sock:
            # A previously stopped VM may still have closed connections in TIME_WAIT.
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                sock.bind(("127.0.0.1", port))
                sock.listen()
            except OSError as error:
                if error.errno == errno.EADDRINUSE:
                    raise port_conflict(service, port) from error
                raise


def lima_config(
    bindings: dict[str, int],
    image: Path | None = None,
    vm: dict[str, Any] | None = None,
    *,
    template: str | None = None,
    folders: list[tuple[str, Path]] | None = None,
) -> str:
    # JSON is also YAML. Only forward the three declared user-facing listeners.
    forwards = [
        {
            "guestIP": "127.0.0.1",
            "hostIP": "127.0.0.1",
            "guestPort": port,
            "hostPort": port,
        }
        for port in bindings.values()
    ]
    if template is None:
        template = (REPO / "qualification/ci/ubuntu-24.04.yaml").read_text()
    if vm:
        for field, value in (
            ("cpus", vm["cpus"]),
            ("memory", f"{vm['memory_gib']}GiB"),
            ("disk", f"{vm['disk_gib']}GiB"),
        ):
            template = re.sub(rf"(?m)^{field}: .+$", f"{field}: {value}", template)
    before, probes, after = template.partition("\nprobes:\n")
    if not probes:
        raise RuntimeError("The Ubuntu Lima template is missing its probes section.")
    if image is None:
        base = (
            before + "\n  - mode: system\n    script: |\n"
            "      #!/bin/sh\n      printf '%s\\n' lima > /etc/campo-sandbox"
        )
    else:
        header, images_key, _ = before.partition("\nimages:\n")
        if not images_key:
            raise RuntimeError(
                "The Ubuntu Lima template is missing its images section."
            )
        fields = image.with_suffix(image.suffix + ".sha256").read_text().split()
        if (
            not image.is_file()
            or not fields
            or not re.fullmatch(r"[a-f0-9]{64}", fields[0])
        ):
            raise RuntimeError("A prepared disk needs its SHA-256 file beside it.")
        images = [
            {
                "location": image.as_uri(),
                "arch": "x86_64",
                "digest": "sha256:" + fields[0],
            }
        ]
        base = (
            header
            + "\nimages: "
            + json.dumps(images)
            + "\nmounts: []\ncontainerd: {system: false, user: false}"
        )
    shared = vault.mounts(folders or [])
    if shared:
        mounts = [vault.lima_mount(path, kind) for kind, path in shared]
        base = base.replace(
            "\nmounts: []", f"\nmountType: 9p\nmounts: {json.dumps(mounts)}", 1
        )
    return (
        base + probes + after + "\nuser: {name: campo, uid: 1000, shell: /bin/bash}\n"
        "propagateProxyEnv: false\nportForwards: "
        + json.dumps(
            [
                *forwards,
                {
                    "guestIP": "0.0.0.0",  # noqa: S104 -- ignore rule, not a listener
                    "guestIPMustBeZero": False,
                    "proto": "any",
                    "ignore": True,
                },
            ]
        )
        + "\n"
    )


class SandboxVM:
    drain_options = DrainOptions()
    install_waits = install_time.Waits(install_time.DEFAULT)
    image_source = "auto"  # Per invocation, not part of desired settings.
    stale_docker_group = False

    def __init__(
        self, lima: str, home: Path, name: str, *, lima_home: Path | None = None
    ) -> None:
        self.lima = lima
        self.lima_home = lima_home
        self.name = name
        self.state = home / (name + ".json")
        self.template = self.state.with_suffix(".yaml")
        self.pending = self.state.with_suffix(".pending.json")

    def run(
        self,
        *args: str,
        capture: bool = False,
        capture_stderr: bool = False,
        data: bytes | None = None,
        timeout: int = COMMAND_TIMEOUT,
    ) -> bytes:
        prefix = ["env", f"LIMA_HOME={self.lima_home}"] if self.lima_home else []
        return (
            execute(
                [*prefix, self.lima, *args],
                timeout,
                data=data,
                output=subprocess.PIPE if capture else None,
                stderr=subprocess.PIPE if capture_stderr else None,
            )
            or b""
        )

    def guest(
        self,
        *args: str,
        capture: bool = False,
        capture_stderr: bool = False,
        data: bytes | None = None,
        timeout: int = COMMAND_TIMEOUT,
    ) -> bytes:
        if self.stale_docker_group:
            args = ("sg", "docker", "-c", "exec " + shlex.join(args))
        return self.run(
            "shell",
            "--workdir=/home/campo.guest",
            self.name,
            *args,
            capture=capture,
            capture_stderr=capture_stderr,
            data=data,
            timeout=timeout,
        )

    def instance_status(self) -> str | None:
        return parse_statuses(self.run("list", "--json", capture=True)).get(self.name)

    def read(self) -> dict[str, Any]:
        return state.migrate(self.read_raw())

    def read_raw(self) -> dict[str, Any]:
        return dict(json.loads(self.state.read_text()))

    @staticmethod
    def release_source(revision: str) -> str:
        return f"{GUEST}/releases/{settings.revision(revision)}/source"

    @staticmethod
    def source(config: dict[str, Any]) -> str:
        return str(config.get("source", GUEST + "/source"))

    def new_record(self, desired: dict[str, Any]) -> dict[str, Any]:
        taken = claimed_ports(self.state.parent, self.name)
        return desired | {"ports": ports(taken), "instance_id": uuid4().hex}

    @staticmethod
    def checkout_revision() -> str:
        try:
            commit = command(
                ["git", "rev-parse", "--verify", "HEAD^{commit}"], capture=True
            )
        except subprocess.CalledProcessError as error:
            raise RuntimeError(
                "Run Campo from a Git checkout or set an exact revision."
            ) from error
        return settings.revision(commit.decode().strip())

    @staticmethod
    def validate_revision(revision: str) -> None:
        try:
            kind = command(
                ["git", "cat-file", "-t", settings.revision(revision)], capture=True
            )
            revision_directory(revision, "guest")
        except (FileNotFoundError, subprocess.CalledProcessError) as error:
            raise RuntimeError(
                "Fetch the exact Campo revision with sandbox apply support first."
            ) from error
        if kind != b"commit\n":
            raise RuntimeError("The selected revision must be a commit.")

    def boot(self, config: dict[str, Any], *, resize: bool = False) -> None:
        folders = vault.folders(config, self.state.parent)
        vm = config.get("vm", settings.DEFAULT_VM | {"base": config.get("base")})
        bindings = config["ports"]
        status = self.instance_status()
        if resize:
            self.reconfigure(vm, folders)
            status = self.instance_status()
        if status != "Running":
            require_free_ports(bindings)
        if status is None:
            if shutil.disk_usage(self.state.parent).free < FIRST_BOOT_FREE:
                raise RuntimeError(
                    f"The first boot needs at least {FIRST_BOOT_FREE // 1024**3} GiB "
                    "free for the guest and images."
                )
            image = Path(vm["base"]) if vm["base"] else None
            self.template.write_text(lima_config(bindings, image, vm, folders=folders))
            self.start_lima(
                "--arch=x86_64",
                "--name",
                self.name,
                str(self.template),
            )
            if image is None:
                self.finish_guest_boot(restart=True)
        elif status != "Running":
            self.start_lima(self.name)
        elif self.pending.exists() and not self.state.exists():
            self.finish_guest_boot()
        if status is not None:
            self._drain_command("resume")

    def start_lima(self, *args: str) -> None:
        waits = self.install_waits
        self.run(
            "start",
            "--tty=false",
            f"--timeout={waits.total}s",
            *args,
            timeout=waits.total + install_time.OVERHEAD,
        )

    def _wait_for_cloud_init(self) -> None:
        try:
            self.guest(
                "cloud-init", "status", "--wait", timeout=self.install_waits.total
            )
        except subprocess.CalledProcessError as error:
            if error.returncode != 2:
                raise
            # cloud-init 26.1 exits 2 on Lima's deprecated users.0 fields even with no errors.
            raw = self.guest(
                "sh", "-c", "cloud-init status --format json || true", capture=True
            )
            r = json.loads(raw)
            if (
                r.get("status") != "done"
                or r.get("errors")
                or (set(r.get("recoverable_errors") or {}) - {"DEPRECATED"})
            ):
                raise

    def finish_guest_boot(self, *, restart: bool = False) -> None:
        # A retry may find a running VM even though cloud-init was still installing Docker.
        self._wait_for_cloud_init()
        has_group = b"docker" in self.guest("id", "-Gn", capture=True).split()
        if has_group and not restart:
            return
        # The account now has the group, but the original multiplexed login does not.
        # Use the group for the drain, then restart so future CLI calls use a fresh login.
        self.stale_docker_group = not has_group
        try:
            self.shutdown_for_snapshot()
            self.start_lima(self.name)
        finally:
            self.stale_docker_group = False

    def _drain_command(
        self,
        action: str,
        *args: str,
        capture_stderr: bool = False,
        timeout: int | None = None,
    ) -> None:
        run_guest(self, action, *args, capture_stderr=capture_stderr, timeout=timeout)

    def quiesce(self) -> None:
        """Wait for all live Paperclip runs to finish, or refuse a planned halt."""
        if self.drain_options.force:
            print(
                "Skipping Paperclip drain (--force); active work may be interrupted.",
                flush=True,
            )
            return
        try:
            self._drain_command("drain", str(self.drain_options.timeout))
        except subprocess.SubprocessError as error:
            raise RuntimeError(
                "Paperclip drain not confirmed. Sandbox left running. "
                "Retry with --drain-timeout or use --force to stop anyway."
            ) from error

    def shutdown_for_snapshot(self) -> None:
        self.quiesce()
        self.poweroff()

    def shutdown_for_restore(self) -> None:
        """Power off for a restore, cancelling live runs best-effort first.

        Unlike quiesce, this never refuses or waits on Paperclip: the guest
        is powered off and the snapshot applied even when a run will not
        stop or Paperclip does not answer.
        """
        print(
            "Cancelling live Paperclip runs before restoring "
            f"(up to {RESTORE_CANCEL_WAIT_SECONDS} seconds).",
            flush=True,
        )
        try:
            self._drain_command(
                "cancel",
                str(RESTORE_CANCEL_WAIT_SECONDS),
                timeout=(
                    RESTORE_CANCEL_WAIT_SECONDS + RESTORE_CANCEL_HOST_MARGIN_SECONDS
                ),
            )
        except (OSError, subprocess.SubprocessError) as error:
            # Includes subprocess.TimeoutExpired from lab.run: power off
            # regardless, as the guest cancel is best-effort only.
            print(
                f"Run cancellation did not complete ({error}); restoring anyway.",
                flush=True,
            )
        self.poweroff()

    def poweroff(self) -> None:
        """Let the guest stop Docker and its services before the VM halts."""
        try:
            self.guest("sudo", "-n", "systemctl", "poweroff", "--no-block")
        except subprocess.CalledProcessError as error:
            # systemd stops sshd before Lima's multiplexed SSH session returns, so
            # this call exits 255 even when the guest powers off cleanly. Only
            # accept that exit code; the stop wait below still decides the outcome.
            if error.returncode != 255:
                raise
        # Leave time for Docker and the guest OS to flush after services stop.
        deadline = time.monotonic() + 180
        while time.monotonic() < deadline:
            if self.instance_status() == "Stopped":
                return
            time.sleep(2)
        raise RuntimeError(
            "The guest is still shutting down. Retry once it has stopped."
        )

    def reconfigure(self, vm: dict[str, Any], folders: list[tuple[str, Path]]) -> None:
        path = self.state.parent / "vm" / self.name / "lima.yaml"
        if not path.is_file():
            raise RuntimeError(
                "The existing Lima VM is missing; refusing to recreate it."
            )
        from ruamel.yaml import YAML

        live = YAML(typ="safe").load(path.read_text())
        memory = f"{vm['memory_gib']}GiB"
        edits = vault.lima_edits(live, folders)
        if live.get("cpus", 3) != vm["cpus"] or live.get("memory", "8GiB") != memory:
            edits.append(f'.cpus = {vm["cpus"]} | .memory = "{memory}"')
        if not edits:
            return
        if self.instance_status() == "Running":
            self.shutdown_for_snapshot()
        self.run("edit", "--tty=false", "--set", " | ".join(edits), self.name)

    @property
    def forwarding_log(self) -> Path:
        return self.state.parent / "vm" / self.name / "ha.stderr.log"

    def forwarding_log_position(self) -> tuple[int, int] | None:
        try:
            info = self.forwarding_log.stat()
        except FileNotFoundError:
            return None
        return info.st_ino, info.st_size

    def check_forwarding_conflicts(
        self, bindings: dict[str, int], previous: tuple[int, int] | None = None
    ) -> None:
        log = self.forwarding_log
        if not log.is_file():
            return
        with log.open("rb") as source:
            # A start can recreate the log. Follow the saved offset only on the same file.
            info = os.fstat(source.fileno())
            if previous and previous[0] == info.st_ino and previous[1] <= info.st_size:
                source.seek(previous[1])
            for raw_line in source:
                if b"address already in use" not in raw_line:
                    continue
                line = raw_line.decode(errors="replace")
                for service, port in bindings.items():
                    if re.search(rf"127\.0\.0\.1:{port}\b", line):
                        raise port_conflict(service, port)


def lima_mounts(state: Path, name: str) -> set[str]:
    """The guest mount points recorded in a sandbox's Lima configuration."""
    path = state / "vm" / name / "lima.yaml"
    if not path.is_file():
        return set()
    from ruamel.yaml import YAML

    live = YAML(typ="safe").load(path.read_text()) or {}
    return {str(mount.get("mountPoint")) for mount in live.get("mounts") or []}
