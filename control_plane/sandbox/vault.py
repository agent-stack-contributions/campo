"""Attach an operator-managed vault or export notes from a sandbox."""

import json
import os
import re
import shutil
import tarfile
from pathlib import Path
from typing import Any, BinaryIO

from control_plane.sandbox.settings import atomic_json, file_ref, mapping

# Keep the mount outside the stack directory so it cannot hide existing state.
EXTERNAL_MOUNT = Path("/mnt/campo-vault")
WORKER_MOUNT = "/opt/knowledge"
# The pinned Hermes image sets HERMES_WRITE_SAFE_ROOT=/opt/data, which blocks
# Hermes file tools from writing to the mounted vault even though the shell can.
# Recheck agent/file_safety.py:get_safe_write_roots() before upgrading Hermes.
WORKER_WRITE_ROOT = f"/opt/data:{WORKER_MOUNT}"


def lima_mount(path: Path) -> dict[str, Any]:
    # Mapped ownership keeps separate worker UIDs from changing host ownership.
    return {
        "location": str(path),
        "mountPoint": str(EXTERNAL_MOUNT),
        "writable": True,
        "9p": {"securityModel": "mapped-xattr"},
    }


def lima_edits(live: dict[str, Any], path: Path | None) -> list[str]:
    mounts = live.get("mounts") or []
    other_mounts = [
        mount
        for mount in mounts
        if mount.get("mountPoint", mount["location"]) != str(EXTERNAL_MOUNT)
    ]
    desired = other_mounts + ([lima_mount(path)] if path is not None else [])
    edits = [f".mounts = {json.dumps(desired)}"] if mounts != desired else []
    if path is not None and live.get("mountType") != "9p":
        if other_mounts:
            raise RuntimeError(
                "The vault needs 9p. Convert the other Lima mounts first."
            )
        edits.append('.mountType = "9p"')
    return edits


def settings(value: object, directory: Path) -> dict[str, Any]:
    if value is None:
        return {}
    configured = mapping(value, {"path"}, "vault")
    return {
        "vault": {"path": file_ref(configured.get("path"), directory, "vault.path")}
    }


def host_path(config: dict[str, Any], state: Path) -> Path | None:
    if "vault" not in config:
        return None
    requested = Path(config["vault"]["path"])
    folder = requested.resolve()
    home = Path.home().resolve()
    registry = state.resolve()
    if home.is_relative_to(folder):
        raise ValueError("vault.path must be a dedicated vault directory.")
    if folder.is_relative_to(registry) or registry.is_relative_to(folder):
        raise ValueError("Keep the vault outside Campo's sandbox state directory.")
    if not folder.is_dir() or not os.access(folder, os.R_OK | os.W_OK | os.X_OK):
        raise RuntimeError(
            f"The external vault is missing or inaccessible: {requested}"
        )
    return folder


def require_exclusive(folder: Path, state: Path, sandbox: str) -> None:
    """Refuse a vault folder that another sandbox on this host already mounts."""
    from control_plane.sandbox.cli import SANDBOX_NAME

    for record in state.glob("campo-*.json"):
        match = re.fullmatch(rf"(campo-{SANDBOX_NAME})(\.pending)?\.json", record.name)
        if match is None or match[1] == sandbox or not record.is_file():
            continue
        other = match[1]
        saved = json.loads(record.read_text())
        if match[2]:
            saved = saved.get("target", {})
        if "vault" not in saved:
            continue
        claimed = Path(saved["vault"]["path"]).resolve()
        if folder.is_relative_to(claimed) or claimed.is_relative_to(folder):
            raise ValueError(
                f"Sandbox {other.removeprefix('campo-')} already mounts this vault. "
                "Detach it there or give each sandbox its own vault directory."
            )


def require_mount() -> None:
    if not EXTERNAL_MOUNT.is_mount():
        raise RuntimeError("The external vault is not mounted. Check vault.path.")


def worker_path(state: Path, inventory: dict[str, Any]) -> Path | None:
    if not inventory.get("stack_shared_vault"):
        return None
    if inventory.get("stack_shared_vault_mount"):
        require_mount()
        return EXTERNAL_MOUNT
    return state / "knowledge/vault"


def set_inventory(inventory: dict[str, Any], external: bool) -> None:
    inventory["stack_shared_vault"] = True
    if external:
        inventory["stack_shared_vault_mount"] = str(EXTERNAL_MOUNT)
    else:
        inventory.pop("stack_shared_vault_mount", None)


def bind_worker(service: dict[str, Any], path: Path | None) -> None:
    # The vault owns this one target. Keep the worker's other binds and volumes.
    volumes = service["volumes"]
    service["volumes"] = [
        bind
        for bind in volumes
        if (bind.split(":")[1] if isinstance(bind, str) else bind["target"])
        != WORKER_MOUNT
    ]
    if path is not None:
        service["environment"]["CAMPO_VAULT"] = WORKER_MOUNT
        service["environment"]["HERMES_WRITE_SAFE_ROOT"] = WORKER_WRITE_ROOT
        service["volumes"].append(f"{path}:{WORKER_MOUNT}")
    else:
        service["environment"].pop("CAMPO_VAULT", None)
        service["environment"].pop("HERMES_WRITE_SAFE_ROOT", None)


def update_workers(file: Path, workers: list[str], path: Path | None) -> None:
    if workers:
        overlay = json.loads(file.read_text())
        for worker in workers:
            bind_worker(overlay["services"][worker], path)
        atomic_json(file, overlay)


def extract(archive: BinaryIO, destination: Path) -> None:
    destination.mkdir(mode=0o700)
    try:
        with tarfile.open(fileobj=archive, mode="r|") as notes:
            for entry in notes:
                relative = Path(entry.name)
                # The guest can write the archive contents. Allow only files
                # and directories below the new export folder.
                if (
                    relative.is_absolute()
                    or ".." in relative.parts
                    or not (entry.isfile() or entry.isdir())
                ):
                    raise ValueError(f"Unsafe vault entry: {entry.name!r}")
                # Desktop settings can load plugins or carry machine-specific
                # state. A portable vault opens with the reader's own settings.
                if ".obsidian" in relative.parts:
                    continue
                target = destination / relative
                if entry.isdir():
                    target.mkdir(mode=0o700, parents=True, exist_ok=True)
                    continue
                source = notes.extractfile(entry)
                if source is None:
                    raise ValueError(f"Cannot read vault entry: {entry.name!r}")
                target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                with source, target.open("xb") as output:
                    target.chmod(0o600)
                    shutil.copyfileobj(source, output)
    except (OSError, ValueError, tarfile.TarError):
        shutil.rmtree(destination)
        raise
