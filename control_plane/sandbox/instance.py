"""Operate an applied Campo sandbox and its guest services."""

import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from control_plane.sandbox import (
    access,
    approvals,
    compute,
    doctor_resources,
    experiments,
    file_checks,
    install_time,
    lifecycle,
    models,
    packages,
    project_tools,
    release,
    runner_memory,
    runner_vm,
    settings,
    testenv,
    vault,
)
from control_plane.sandbox.health import check_forwarded
from control_plane.sandbox.host_command import COMMAND_TIMEOUT
from control_plane.sandbox.release import GUEST, entrypoint
from control_plane.sandbox.shutdown import quiesce
from control_plane.sandbox.vm import SandboxVM, command, lima_mounts

# Snapshot boot starts saved containers directly, including older containers
# with no healthcheck. The host probe still needs time for cold disks and Lima.
SNAPSHOT_PORT_SECONDS = 300


class Sandbox(SandboxVM):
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
        return self._supports(source, "doctor")

    def _supports(self, source: str, feature: str) -> bool:
        try:
            self.guest(*entrypoint(source, "check", feature), data=b"")
            return True
        except subprocess.CalledProcessError:
            return False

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
        request: dict[str, Any] = {}
        if config.get("project_tools"):
            if not self._supports(source, "doctor_tools"):
                raise RuntimeError("Upgrade Campo to run hosted tool checks in doctor.")
            request["tool_names"] = sorted(config["project_tools"])
        if config.get("delivery"):
            request["delivery"] = config["delivery"]
        if config.get("files"):
            request["files"] = vault.applied_files(config)
        if (host_resources := doctor_resources.read_host_cgroup()) is not None:
            request["host_resources"] = host_resources
        if (runner := runner_vm.doctor_request(self)) is not None:
            request["runner"] = runner
        self._show_recovery(source, config)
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

    def manage(  # noqa: PLR0913 -- separate checked tool payload from model keys
        self,
        config: dict[str, Any],
        mode: str,
        *,
        key: str | None = None,
        model_keys: dict[str, str | None] | None = None,
        capture: bool = False,
        hosted: dict[str, Any] | None = None,
    ) -> bytes:
        source = self.source(config)
        if hosted is None:
            hosted = project_tools.delivery_request(config, mode)
        if mode in project_tools.APPLY_MODES:
            release.check_optional_features(
                self._supports,
                source,
                config,
                self.read() if self.state.exists() else {},
                hosted,
            )
        argv = entrypoint(source, "guest", mode)
        waits = self.install_waits
        if waits.total != install_time.DEFAULT:
            argv.insert(1, f"{install_time.ENV}={waits.total}")
        limit = waits.total + install_time.OVERHEAD
        timeout_options: dict[str, Any] = (
            {"timeout": limit} if limit > COMMAND_TIMEOUT else {}
        )
        return self.guest(
            *argv,
            **timeout_options,
            capture=capture,
            data=json.dumps(
                {
                    "ports": config["ports"],
                    "browser_urls": access.urls(
                        self.name.removeprefix("campo-"), config.get("access")
                    ),
                    **models.delivery_request(config, model_keys),
                    **(hosted | compute.request(config) | experiments.request(config)),
                    "organization": config.get("organization"),
                    "board": config.get("board", False),
                    "internet_access": config.get("internet_access", False),
                    **{
                        key: config[key]
                        for key in ("network_zones", "worker_limits", "worker_parking")
                        if key in config
                    },
                    "agent_approvals": config.get("agent_approvals", approvals.DEFAULT),
                    "actions": config.get("actions"),
                    "delivery": config.get("delivery"),
                    "sandbox_name": self.name.removeprefix("campo-"),
                    "forge_access": config.get("git_host", {}).get("access"),
                    "routing": config.get("routing"),
                    "external_vault": bool(config.get("vault")),
                    "files": config.get("files") or {},
                    "packages": packages.request(config.get("packages"))
                    if mode in {"install", "upgrade", "model", "packages", "vault"}
                    else None,
                    "api_key": key,
                    "prepared": bool(settings.applied(config)["vm"]["base"]),
                    "image_source": self.image_source,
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

    def check_ready(self, config: dict[str, Any], *, restoring: bool = False) -> None:
        certificate = self.guest(
            "cat", GUEST + "/private/zulip.crt", capture=True
        ).decode()
        links = access.urls(self.name.removeprefix("campo-"), config.get("access"))
        host = urlsplit(links["zulip"]).hostname if links else None
        timeout = {"paperclip_timeout": SNAPSHOT_PORT_SECONDS} if restoring else {}
        check_forwarded(config["ports"], certificate, host, **timeout)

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

    def stop(self) -> None:
        status = self.instance_status()
        if status == "Running":
            quiesce(self)
            self.poweroff()
            self.unpublish_access()
        elif status in (None, "Stopped"):
            self.unpublish_access()
        else:
            raise RuntimeError(f"Cannot stop the sandbox while the VM is {status}.")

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

    def _show_recovery(self, source: str, config: dict[str, Any]) -> None:
        port = config["ports"]["paperclip"]
        links = access.urls(self.name.removeprefix("campo-"), config.get("access"))
        board = links.get("paperclip", f"http://127.0.0.1:{port}")
        try:
            # Older guests may not have this helper. Keep both commands useful
            # before an upgrade and when Paperclip has not started yet.
            self.guest(*entrypoint(source, "check", "recovery"), data=b"", timeout=5)
        except subprocess.CalledProcessError:
            print("Work waiting for your decision: unavailable (upgrade the sandbox).")
            return
        except (OSError, subprocess.TimeoutExpired):
            print("Work waiting for your decision: could not reach the guest.")
            return
        try:
            # Bound the entire read so the report cannot hold up other checks.
            self.guest(
                *entrypoint(source, "recovery", str(port), board), data=b"", timeout=20
            )
        except (OSError, subprocess.SubprocessError):
            print("Paperclip recovery report unavailable or incomplete.", flush=True)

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
        print(f"{self.name}: {status or 'VM not created'}", flush=True)
        try:
            pending = json.loads(self.pending.read_text())
        except FileNotFoundError:
            pending = None
        if pending:
            print(f"Unfinished apply: {pending['mode']}", flush=True)
        applied = self.state.is_file()
        if applied:
            config = self.read()
            print(f"Last applied revision: {config['revision']}", flush=True)
            internet = "on" if config.get("internet_access") else "off"
            print(f"Internet access: {internet}", flush=True)
        if status != "Running":
            return
        if applied:
            self.urls()
            source = self.source(config)
            self.guest(*entrypoint(source, "install", "--status"))
            self._show_recovery(source, config)
        elif pending and pending["mode"] == "install":
            source = self.source(pending["target"])
            try:
                self.guest(*entrypoint(source, "check", "install"), data=b"")
            except subprocess.CalledProcessError:
                print(
                    "Guest installer status is unavailable; its source may not be staged yet."
                )
            else:
                self.guest(*entrypoint(source, "install", "--status"), data=b"")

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
        runner_memory.forget(self)
        self.state.unlink(missing_ok=True)
        self.pending.unlink(missing_ok=True)
