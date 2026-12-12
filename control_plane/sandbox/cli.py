"""Manage a named Campo-owned Lima guest from the release checkout."""

import argparse
import errno
import fcntl
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tarfile
import tempfile
import time
from pathlib import Path
from typing import Any, BinaryIO
from urllib.parse import urlsplit
from uuid import uuid4

from control_plane.sandbox import (
    access,
    approvals,
    file_checks,
    handoff,
    lifecycle,
    models,
    packages,
    runner_vm,
    settings,
    state,
    testenv,
    vault,
)
from control_plane.sandbox.health import check_forwarded
from control_plane.sandbox.release import GUEST as GUEST
from control_plane.sandbox.release import ROOT, entrypoint, revision_directory

REPO = ROOT
SANDBOX_NAME = r"[a-z][a-z0-9-]{0,15}"


def command(
    args: list[str],
    *,
    capture: bool = False,
    data: bytes | None = None,
    source: BinaryIO | None = None,
    output: BinaryIO | None = None,
) -> bytes:
    return (
        subprocess.run(  # noqa: S603 -- fixed executables and argument lists, no shell
            args,
            cwd=REPO,
            check=True,
            stdin=source,
            stdout=subprocess.PIPE if capture else output,
            input=data,
            timeout=2700,
        ).stdout
        or b""
    )


def instance_statuses(lima: str) -> dict[str, str]:
    output = command([lima, "list", "--json"], capture=True)
    return {
        str(row["name"]): str(row["status"])
        for row in map(json.loads, output.splitlines())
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


class Sandbox:
    def __init__(self, lima: str, home: Path, name: str) -> None:
        self.lima = lima
        self.name = name
        self.state = home / (name + ".json")
        self.template = self.state.with_suffix(".yaml")
        self.pending = self.state.with_suffix(".pending.json")

    def run(
        self, *args: str, capture: bool = False, data: bytes | None = None
    ) -> bytes:
        return command([self.lima, *args], capture=capture, data=data)

    def guest(
        self, *args: str, capture: bool = False, data: bytes | None = None
    ) -> bytes:
        return self.run(
            "shell",
            "--workdir=/home/campo.guest",
            self.name,
            *args,
            capture=capture,
            data=data,
        )

    def repo(
        self,
        action: str,
        alias: str,
        commit: str,
        *extra: str,
        upload: Path | None = None,
        download: Path | None = None,
    ) -> str:
        if self.instance_status() != "Running":
            raise RuntimeError("Start the sandbox before transferring a repository.")
        config = self.read()
        release_source = self.source(config)
        if upload is not None:
            print(f"Sending {alias} to the sandbox...", flush=True)
            self.guest(*entrypoint(release_source, "lock"), data=b"")
        directory = self.guest("mktemp", "-d", capture=True, data=b"").decode().strip()
        remote = directory + "/handoff.bundle"
        shell = [self.lima, "shell", "--workdir=/tmp", self.name]
        try:
            if upload is not None:
                with upload.open("rb") as source, open(os.devnull, "wb") as sink:
                    command([*shell, "tee", remote], source=source, output=sink)
                if action == "add":
                    print(f"Importing {alias} into Forgejo...", flush=True)
                else:
                    print(
                        f"Preparing a Forgejo pull request for {alias}...", flush=True
                    )
            result = self.guest(
                *entrypoint(
                    release_source,
                    "forge",
                    action,
                    str(config["ports"]["forgejo"]),
                    alias,
                    commit,
                    remote,
                ),
                capture=upload is None or action == "sync",
                data=json.dumps(extra).encode(),
            )
            if download is not None:
                with download.open("wb") as output:
                    command([*shell, "cat", remote], output=output)
            return result.decode()
        finally:
            self.guest("rm", "-r", "--", directory, data=b"")

    def owner_task(self, request: dict[str, str]) -> None:
        if self.instance_status() != "Running":
            raise RuntimeError("Start the sandbox before giving its team a task.")
        source = self.source(self.read())
        try:
            result = self.guest(
                *entrypoint(source, "owner_task"),
                capture=True,
                data=json.dumps(request).encode(),
            )
        except subprocess.CalledProcessError as error:
            # The guest has already printed why Paperclip refused the request.
            raise SystemExit(error.returncode) from None
        print(result.decode().strip())

    def staff(self, request: dict[str, Any]) -> None:
        if self.instance_status() != "Running":
            raise RuntimeError("Start the sandbox before staffing its team.")
        source = self.source(self.read())
        try:
            result = self.guest(
                *entrypoint(source, "staff"),
                capture=True,
                data=json.dumps(request).encode(),
            )
        except subprocess.CalledProcessError as error:
            # The guest has already printed why Paperclip refused the request.
            raise SystemExit(error.returncode) from None
        print(result.decode().strip())

    def supports_doctor(self, source: str) -> bool:
        try:
            self.guest(*entrypoint(source, "check", "doctor"), data=b"")
        except subprocess.CalledProcessError:
            return False
        return True

    def doctor(self) -> None:
        """Run the read-only checks in the guest. Its report streams to the terminal."""
        if self.instance_status() != "Running":
            raise RuntimeError("Start the sandbox before running doctor.")
        config = self.read()
        source = self.source(config)
        if not self.supports_doctor(source):
            raise RuntimeError(
                "This sandbox's Campo revision has no doctor. Upgrade it."
            )
        # Send the saved `delivery:` block so doctor can check the reconciler the
        # operator asked for; a sandbox without one keeps the empty request.
        request: dict[str, Any] = {}
        if config.get("delivery"):
            request["delivery"] = config["delivery"]
        if config.get("files"):
            request["files"] = vault.applied_files(config)
        try:
            self.guest(*entrypoint(source, "doctor"), data=json.dumps(request).encode())
        except subprocess.CalledProcessError as error:
            # The guest has already printed which checks failed and how to fix them.
            raise SystemExit(error.returncode) from None

    def show_files(self) -> None:
        """Print every folder shared with this sandbox. Nothing is mounted."""
        config = self.read()
        shared = vault.declared(config)
        print(f"Folders shared with {self.name}:")
        if not shared:
            print("  none. Add a `files:` block to the sandbox file, then apply it.")
            return
        live = lima_mounts(self.state.parent, self.name)
        for kind, path in shared:
            spec = vault.FOLDERS[kind]
            mode = "read-write" if spec["writable"] else "read-only"
            print(f"  {vault.LABELS[kind]}: {path}")
            at = "mounted" if str(spec["mount"]) in live else "not mounted yet"
            print(f"    agents read it as {spec['worker']} (${spec['env']}), {mode}")
            print(f"    sandbox mount {spec['mount']} ({at})")
            for note in file_checks.notes(kind, path, self.state.parent):
                print(f"    {note}")

    def export_vault(self, destination: Path) -> None:
        if self.instance_status() != "Running":
            raise RuntimeError("Start the sandbox before exporting its vault.")
        if destination.exists() or destination.is_symlink():
            raise RuntimeError(f"Choose a new export folder: {destination}")
        external = bool(self.read().get("vault"))
        directory = (
            str(vault.EXTERNAL_MOUNT) if external else GUEST + "/stack/knowledge/vault"
        )
        shell = [self.lima, "shell", "--workdir=/tmp", self.name]
        try:
            check = (
                ["mountpoint", "-q", directory]
                if external
                else ["test", "-d", directory]
            )
            command([*shell, *check], data=b"")
        except subprocess.CalledProcessError:
            raise RuntimeError("No shared vault in this sandbox.") from None
        with tempfile.TemporaryFile() as output:
            command(
                [
                    *shell,
                    "tar",
                    "-C",
                    directory,
                    "--exclude=./.obsidian",
                    "-cf",
                    "-",
                    ".",
                ],
                data=b"",
                output=output,
            )
            output.seek(0)
            vault.extract(output, destination)
        print(f"Shared vault exported to {destination}")

    def instance_status(self) -> str | None:
        return instance_statuses(self.lima).get(self.name)

    def read(self) -> dict[str, Any]:
        return state.migrate(self.read_raw())

    def read_raw(self) -> dict[str, Any]:
        value: dict[str, Any] = json.loads(self.state.read_text())
        return value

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
            if shutil.disk_usage(self.state.parent).free < 28 * 1024**3:
                raise RuntimeError(
                    "The first boot needs at least 28 GiB free for the guest and images."
                )
            image = Path(vm["base"]) if vm["base"] else None
            self.template.write_text(lima_config(bindings, image, vm, folders=folders))
            self.run(
                "start",
                "--tty=false",
                "--arch=x86_64",
                "--name",
                self.name,
                str(self.template),
            )
            if image is None:
                self.run("stop", self.name)
                self.run("start", "--tty=false", self.name)
        elif status != "Running":
            from control_plane.sandbox.upgrade import refresh_bootstrap

            refresh_bootstrap(self, REPO / "qualification/ci/ubuntu-24.04.yaml")
            self.run("start", "--tty=false", self.name)

    def shutdown_for_snapshot(self) -> None:
        self.guest("sudo", "-n", "systemctl", "poweroff", "--no-block")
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
            self.run("stop", self.name)
        self.run(
            "edit",
            "--tty=false",
            "--set",
            " | ".join(edits),
            self.name,
        )

    def up(self) -> None:
        lifecycle.clear_completed(self)
        if self.pending.exists():
            raise RuntimeError(
                "An apply is incomplete. Use sandbox status, then retry apply or recover."
            )
        if not self.state.exists():
            raise RuntimeError(
                "No applied settings. Run sandbox apply NAME FILE first."
            )
        config = self.read()
        if self.instance_status() is None:
            raise RuntimeError(
                "The existing Lima VM is missing; refusing to recreate it."
            )
        previous_log = self.forwarding_log_position()
        self.boot(config)
        try:
            self.resume(config)
            self.check_ready(config)
        finally:
            self.check_forwarding_conflicts(config["ports"], previous_log)
        self.publish_access(config)
        self.urls()

    def stage_source(self, config: dict[str, Any]) -> None:
        destination = self.source(config)
        payload = command(["git", "archive", config["revision"]], capture=True)
        self.guest(
            "sh",
            "-c",
            'set -eu; if [ -d "$1" ]; then cat >/dev/null; exit; fi; mkdir -p "$1.tmp"; tar -xf - -C "$1.tmp"; mv -T "$1.tmp" "$1"',
            "sh",
            destination,
            data=payload,
        )

    def upload_bundle(self, config: dict[str, Any], bundle: Path) -> None:
        hub = f"{GUEST}/releases/{config['revision']}"
        # Pipe over Lima SSH; don't mount the host or put multi-GiB artifacts in RAM.
        with bundle.open("rb") as source:
            command(
                [
                    self.lima,
                    "shell",
                    "--workdir=/tmp",
                    self.name,
                    "sh",
                    "-c",
                    'set -eu; umask 077; cat > "$1.tmp"; mv -T "$1.tmp" "$1"',
                    "sh",
                    hub + "/inputs.tar",
                ],
                source=source,
            )

    def manage(
        self,
        config: dict[str, Any],
        mode: str,
        *,
        key: str | None = None,
        model_keys: dict[str, str | None] | None = None,
        capture: bool = False,
    ) -> bytes:
        model = config.get("model")
        public_model = models.public(model) if model else None
        selections = config.get("agent_models")
        catalog = models.catalog(config)
        model_request = (
            {
                "agent_models": {
                    role: models.public(route) for role, route in selections.items()
                },
                "model_keys": model_keys or {},
            }
            if selections is not None
            else {}
        )
        if catalog:
            model_request["catalog"] = {
                alias: models.public(route) for alias, route in catalog.items()
            }
        return self.guest(
            *entrypoint(self.source(config), "guest", mode),
            capture=capture,
            data=json.dumps(
                {
                    "ports": config["ports"],
                    "browser_urls": access.urls(
                        self.name.removeprefix("campo-"), config.get("access")
                    ),
                    "model": public_model,
                    **model_request,
                    "organization": config.get("organization"),
                    "board": config.get("board", False),
                    "internet_access": config.get("internet_access", False),
                    "agent_approvals": config.get("agent_approvals", approvals.DEFAULT),
                    "actions": config.get("actions"),
                    "delivery": config.get("delivery"),
                    "sandbox_name": self.name.removeprefix("campo-"),
                    "forge_access": config.get("forge", {}).get("access"),
                    "routing": config.get("routing"),
                    "external_vault": bool(config.get("vault")),
                    "files": config.get("files") or {},
                    "packages": packages.request(config.get("packages"))
                    if mode in {"install", "upgrade", "model", "packages", "vault"}
                    else None,
                    "api_key": key,
                    "prepared": bool(settings.applied(config)["vm"]["base"]),
                    "instance_id": config.get("instance_id", ""),
                    "previous_source": self.source(self.read())
                    if self.state.exists()
                    else None,
                }
            ).encode(),
        )

    def resume(self, config: dict[str, Any]) -> None:
        if config.get("source"):
            self.manage(config, "resume")
        elif config.get("model"):
            model = {k: v for k, v in config["model"].items() if k != "api_key_file"}
            self.guest(
                *entrypoint(
                    f"{GUEST}/source",
                    "install",
                    json.dumps(config["ports"]),
                    json.dumps(model),
                ),
                data=b"{}",
            )

    def check_ready(self, config: dict[str, Any]) -> None:
        certificate = self.guest(
            "cat", GUEST + "/private/zulip.crt", capture=True
        ).decode()
        links = access.urls(self.name.removeprefix("campo-"), config.get("access"))
        if links:
            check_forwarded(
                config["ports"], certificate, urlsplit(links["zulip"]).hostname
            )
        else:
            check_forwarded(config["ports"], certificate)

    def publish_access(self, config: dict[str, Any]) -> None:
        if config.get("access"):
            cert = self.guest(
                "cat", GUEST + "/private/zulip.crt", capture=True
            ).decode()
            access.sync(
                self.name.removeprefix("campo-"),
                config["access"],
                config["instance_id"],
                config["ports"],
                cert,
            )

    def unpublish_access(self) -> None:
        if self.state.is_file():
            config = self.read()
        elif self.pending.is_file():
            config = json.loads(self.pending.read_text())["target"]
        else:
            return
        if config.get("access"):
            access.sync(
                self.name.removeprefix("campo-"),
                config["access"],
                config["instance_id"],
                config["ports"],
            )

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

    def urls(self) -> None:
        config = self.read()
        links = access.urls(self.name.removeprefix("campo-"), config.get("access"))
        if links:
            print(f"Open sandbox  {links['home']}")
        else:
            ports = config["ports"]
            links = {
                "paperclip": f"http://127.0.0.1:{ports['paperclip']}",
                "zulip": f"https://chat.campo.localhost:{ports['zulip']}",
                "forgejo": f"http://127.0.0.1:{ports['forgejo']}",
            }
        for service, label in access.SERVICES.items():
            print(f"{label:<14}{links[service]}")

    def status(self) -> None:
        status = self.instance_status()
        print(f"{self.name}: {status or 'VM not created'}")
        if self.pending.exists():
            print(f"Unfinished apply: {json.loads(self.pending.read_text())['mode']}")
        if self.state.exists():
            print(f"Last applied revision: {self.read()['revision']}")
            access = "on" if self.read().get("internet_access") else "off"
            print(f"Internet access: {access}")
        if status == "Running" and self.state.exists():
            self.urls()
            self.guest(*entrypoint(self.source(self.read()), "install", "--status"))

    @property
    def repository_state(self) -> Path:
        # Each instance gets its own admission records even when a name is reused.
        return self.state.with_suffix(f".{self.read()['instance_id']}.repos")

    def destroy(self) -> None:
        if self.state.is_file() and self.read().get("instance_id"):
            environments = testenv.parent_directory(self)
            if environments.is_dir() and any(environments.iterdir()):
                raise RuntimeError("Destroy this sandbox's test environments first.")
            if runner_vm.directory(self).is_dir():
                raise RuntimeError("Destroy this sandbox's Runner VM first.")
        self.unpublish_access()
        if self.instance_status() is not None:
            self.run("delete", "--force", self.name)
        self.template.unlink(missing_ok=True)
        if (
            self.state.exists()
            and self.read().get("instance_id")
            and self.repository_state.is_dir()
        ):
            shutil.rmtree(self.repository_state)
        self.state.unlink(missing_ok=True)
        self.pending.unlink(missing_ok=True)


def lima_mounts(state: Path, name: str) -> set[str]:
    """The guest mount points recorded in a sandbox's Lima configuration."""
    path = state / "vm" / name / "lima.yaml"
    if not path.is_file():
        return set()
    from ruamel.yaml import YAML

    live = YAML(typ="safe").load(path.read_text()) or {}
    return {str(mount.get("mountPoint")) for mount in live.get("mounts") or []}


def git_author(checkout: Path) -> tuple[str, str]:
    identity = (
        command(
            [
                "git",
                "-C",
                str(checkout),
                "-c",
                "user.useConfigOnly=true",
                "var",
                "GIT_AUTHOR_IDENT",
            ],
            capture=True,
        )
        .decode()
        .strip()
    )
    author, separator, _date = identity.rpartition("> ")
    name, email_separator, email = author.rpartition(" <")
    if not (separator and email_separator and name and email):
        raise ValueError(
            "Set your Git user.name and user.email in the author checkout."
        )
    return name, email


def _main_repo() -> None:
    parser = argparse.ArgumentParser(
        prog="campo sandbox repo", description=handoff.__doc__
    )
    handoff.arguments(parser)
    args = parser.parse_args(sys.argv[3:])
    if args.repo_action == "collect":
        os.umask(0o077)
        try:
            author = (
                git_author(args.author_from.resolve()) if args.author_from else None
            )
            handoff.collect(args.handoff.resolve(), args.into.absolute(), author=author)
        except (
            RuntimeError,
            OSError,
            ValueError,
            KeyError,
            subprocess.SubprocessError,
        ) as error:
            parser.exit(1, f"Campo: {error}\n")
        return
    args.action = "repo"
    operate(parser, args)


def main() -> None:
    if sys.argv[1:3] == ["sandbox", "repo"]:
        _main_repo()
        return
    parser = argparse.ArgumentParser(prog="campo", description=__doc__)
    parser.add_argument("scope", choices=["sandbox"])
    actions = parser.add_subparsers(dest="action", required=True)
    actions.add_parser("list", help="List saved sandboxes and their VM status")
    descriptions = {
        "up": "Start or resume the last applied settings",
        "review": "Show applied settings or compare a YAML file",
        "apply": "Create or update a sandbox from YAML",
        "recover": "Restore an interrupted upgrade",
        "status": "Show VM and apply status",
        "doctor": "Check credentials, review gate and tooling without changing anything",
        "credentials": "Print the private sign-in details",
        "stop": "Stop the VM without deleting data",
        "destroy": "Delete the VM and its data",
    }
    for action, description in descriptions.items():
        sub = actions.add_parser(action, help=description)
        sub.add_argument("name")
        if action == "review":
            sub.add_argument("file", nargs="?", type=Path)
        if action == "apply":
            sub.add_argument("file", type=Path)
            sub.add_argument(
                "--keep-failed",
                action="store_true",
                help="leave a failed upgrade in place for inspection instead of "
                "restoring the snapshot; run recover afterwards",
            )
        if action == "destroy":
            sub.add_argument(
                "--yes", action="store_true", help="confirm VM and data deletion"
            )
    repo = actions.add_parser("repo", help="Import and export repository handoffs")
    handoff.arguments(repo)
    test = actions.add_parser("test", help="Manage a shared disposable test VM")
    testenv.arguments(test)
    runner = actions.add_parser(
        "runner", help="Manage the Forgejo Actions Runner VM (x86-64 Linux KVM)"
    )
    runner_vm.arguments(runner)
    shared = actions.add_parser("files", help="Show the folders shared with a sandbox")
    shared.add_argument("name")
    knowledge = actions.add_parser("vault", help="Export the shared knowledge vault")
    export = knowledge.add_subparsers(dest="vault_action", required=True).add_parser(
        "export"
    )
    export.add_argument("name")
    export.add_argument("--out", type=Path, required=True, metavar="FOLDER")
    task = actions.add_parser(
        "task", help="Give the team a task or a comment as the owner"
    )
    task.add_argument("name")
    target = task.add_mutually_exclusive_group(required=True)
    target.add_argument("--to", metavar="AGENT", help='a team agent\'s name, or "lead"')
    target.add_argument(
        "--comment-on", metavar="TASK", help="a task identifier such as CAM-16"
    )
    task.add_argument("--title", help="the task title, required with --to")
    task.add_argument(
        "--body-file",
        type=Path,
        required=True,
        metavar="FILE",
        help="Markdown text, or - to read standard input",
    )
    people = actions.add_parser("staff", help="List, hire or retire team agents")
    people.add_argument("name")
    staff_commands(people)
    args = parser.parse_args()
    if args.action == "task" and args.to and not args.title:
        parser.error("Give the task a --title.")
    operate(parser, args)


def operate(parser: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    if args.action != "list" and not re.fullmatch(SANDBOX_NAME, args.name):
        parser.error("Use a name with 1 to 16 lowercase letters, digits or hyphens.")
    lima = shutil.which("limactl")
    if not lima and args.action not in ("list", "review"):
        parser.error("Install Lima 2.3 or later and QEMU before running this command.")
    state_home = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")
    home = (state_home / "campo").resolve()
    os.environ["LIMA_HOME"] = str(home / "vm")
    try:
        if args.action == "list":
            list_sandboxes(home, lima)
            return
        os.umask(0o077)
        home.mkdir(mode=0o700, parents=True, exist_ok=True)
        with (home / ".lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            dispatch(Sandbox(lima or "limactl", home, "campo-" + args.name), args)
    except (
        RuntimeError,
        OSError,
        ValueError,
        KeyError,
        subprocess.SubprocessError,
        tarfile.TarError,
    ) as error:
        parser.exit(1, f"Campo: {error}\n")


def dispatch(lab: Sandbox, args: argparse.Namespace) -> None:
    match args.action:
        case "review":
            lifecycle.review(lab, args.file)
            return
        case "apply":
            lifecycle.apply(lab, args.file, keep_failed=args.keep_failed)
            return
        case "recover":
            lifecycle.recover(lab)
            return
        case "up":
            lab.up()
            return
    if lab.pending.exists() and args.action in (
        "repo",
        "credentials",
        "test",
        "runner",
        "vault",
        "files",
        "task",
        "staff",
        "doctor",
    ):
        raise RuntimeError(
            "Complete the outstanding apply or recover before accessing the sandbox."
        )
    if not lab.state.is_file() and not lab.pending.is_file():
        raise RuntimeError(f"No Campo sandbox named {args.name}.")
    if args.action == "staff":
        lab.staff(staff_request(args))
        return
    dispatch_existing(lab, args)


def staff_commands(people: argparse.ArgumentParser) -> None:
    """The `staff list/add/remove` command line, one subparser each."""
    jobs = people.add_subparsers(dest="staff_action", required=True)
    listing = jobs.add_parser(
        "list", help="Show who is staffed, from the Paperclip record"
    )
    listing.add_argument("--all", action="store_true", help="include retired agents")
    listing.add_argument("--json", action="store_true", help="print JSON")
    hiring = jobs.add_parser("add", help="Hire one agent through the staffing path")
    hiring.add_argument(
        "--name",
        dest="agent_name",
        required=True,
        metavar="NAME",
        help="the agent's display name",
    )
    hiring.add_argument(
        "--identity", required=True, metavar="SLUG", help="a stable slug"
    )
    hiring.add_argument("--role", help="a role pool from the sandbox policy")
    hiring.add_argument(
        "--access", help="the native Paperclip role that maps Forgejo access"
    )
    hiring.add_argument("--seniority", help="junior, standard or senior")
    hiring.add_argument("--model", help="a model key from the sandbox catalog")
    hiring.add_argument(
        "--instructions",
        type=Path,
        metavar="FILE",
        help="SOUL text that replaces the default instructions",
    )
    hiring.add_argument(
        "--can-hire", action="store_true", help="let this agent create agents"
    )
    hiring.add_argument(
        "--reports-to", metavar="IDENTITY", help="another agent's identity"
    )
    removing = jobs.add_parser("remove", help="Retire an agent and revoke its access")
    removing.add_argument("identity", metavar="IDENTITY", help="the identity to retire")
    removing.add_argument(
        "--reassign-to",
        metavar="IDENTITY",
        help="hand this agent's reports to another identity first",
    )


def staff_request(args: argparse.Namespace) -> dict[str, Any]:
    """The request the guest acts on; the host only parses the command line."""
    if args.staff_action == "list":
        return {"action": "list", "all": args.all, "json": args.json}
    if args.staff_action == "remove":
        return {
            "action": "remove",
            "identity": args.identity,
            "reassign_to": args.reassign_to,
        }
    request: dict[str, Any] = {
        "action": "add",
        "identity": args.identity,
        "name": args.agent_name,
        "can_hire": args.can_hire,
        "instructions": args.instructions.read_text() if args.instructions else None,
    }
    for key in ("role", "access", "seniority", "model", "reports_to"):
        value = getattr(args, key)
        if value:
            request[key] = value
    return request


def task_request(args: argparse.Namespace) -> dict[str, str]:
    path = args.body_file
    request = {"body": sys.stdin.read() if str(path) == "-" else path.read_text()}
    if args.to:
        return request | {"to": args.to, "title": args.title}
    return request | {"issue": args.comment_on}


def confirmed_destroy(lab: Sandbox, args: argparse.Namespace) -> None:
    if args.yes or input(f"Delete {args.name} and all its sandbox data? [y/N] ") == "y":
        lab.destroy()


def dispatch_existing(lab: Sandbox, args: argparse.Namespace) -> None:
    match args.action:
        case "repo":
            handoff.dispatch(lab, args)
        case "test" | "runner":
            (testenv if args.action == "test" else runner_vm).dispatch(lab, args)
        case "files":
            lab.show_files()
        case "vault":
            lab.export_vault(args.out.absolute())
        case "task":
            lab.owner_task(task_request(args))
        case "doctor" | "status":
            getattr(lab, args.action)()
        case "credentials":
            lab.urls()
            print("\nSign-in credentials", flush=True)
            # Stream directly to stdout. Capturing would unnecessarily retain the secrets.
            lab.guest("cat", GUEST + "/private/credentials.txt")
        case "stop":
            lab.unpublish_access()
            lab.run("stop", lab.name)
        case "destroy":
            confirmed_destroy(lab, args)
