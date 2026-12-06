"""Attach an operator-managed vault or export notes from a sandbox."""

import os
import shutil
import tarfile
from pathlib import Path
from typing import Any, BinaryIO

from campo_app.sandbox.settings import file_ref, mapping

# Lima mounts the share before install. Keep it outside the stack directory so
# the fresh-install check doesn't mistake it for existing sandbox state.
# The Lima mount, worker binds and export must agree. Test a fresh install,
# a managed worker and an export after a rebuild if this path changes.
EXTERNAL_MOUNT = Path("/mnt/campo-vault")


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
