"""Share operator folders with a sandbox and export notes from it.

Campo mounts the vault, inputs, and outputs from outside the sandbox. Staging
lives inside the sandbox. One table (`FOLDERS`) describes the worker mounts.

`files.inputs` is read-only for agents, enforced at both the VM mount and the
worker bind. `files.outputs` is writable and exclusive across sandboxes.
"""

import json
import os
import re
import shutil
import tarfile
from collections.abc import Iterable
from pathlib import Path
from typing import Any, BinaryIO, cast

from control_plane.sandbox.settings import atomic_json, file_ref, mapping

# Keep the mounts outside the stack directory so they cannot hide existing state.
EXTERNAL_MOUNT = Path("/mnt/campo-vault")
WORKER_MOUNT = "/opt/knowledge"

# One table for the folders Campo shares into a sandbox. `mount` is the guest
# mount point of the host share, `worker` the path inside every worker, `env`
# the variable that names that path, and `writable` whether agents may write.
FOLDERS: dict[str, dict[str, Any]] = {
    "vault": {
        "mount": EXTERNAL_MOUNT,
        "worker": WORKER_MOUNT,
        "env": "CAMPO_VAULT",
        "writable": True,
    },
    "inputs": {
        "mount": Path("/mnt/campo-inputs"),
        "worker": "/opt/files/inputs",
        "env": "CAMPO_INPUTS",
        "writable": False,
    },
    "outputs": {
        "mount": Path("/mnt/campo-outputs"),
        "worker": "/opt/files/outputs",
        "env": "CAMPO_OUTPUTS",
        "writable": True,
    },
    "staging": {
        "mount": Path("staging"),  # Relative to the guest stack root.
        "worker": "/opt/files/staging",
        "env": "CAMPO_STAGING",
        "writable": True,
    },
}
# Only these folders can come from the host through Lima.
KINDS = ("vault", "inputs", "outputs")
# Names the worker's own folder inside the outputs folder.
OUTPUT_HOME_ENV = "CAMPO_OUTPUT_HOME"
# The lead's folder name; hired workers use their Compose service name.
LEAD_OUTPUTS = "lead"
ZONE_LABEL = "org.campo.worker-zone"
# Operator-facing names, matching the YAML the operator wrote.
LABELS = {
    "vault": "vault.path",
    "inputs": "files.inputs",
    "outputs": "files.outputs",
}
# The pinned Hermes image sets HERMES_WRITE_SAFE_ROOT=/opt/data, which blocks
# Hermes file tools from writing to a mounted folder even though the shell can.
# Recheck agent/file_safety.py:get_safe_write_roots() before upgrading Hermes.
WRITE_ROOT_BASE = "/opt/data"


def mounts(value: object) -> list[tuple[str, Path]]:
    """The shared folders as mountable host paths, in declaration order.

    A bare path still means the vault, so callers that only share one folder keep
    working.
    """
    if value is None:
        return []
    if isinstance(value, (str, Path)):
        return [("vault", Path(value))]
    folders = cast(Iterable[tuple[str, Path]], value)
    return [(kind, Path(path)) for kind, path in folders]


def declared(config: dict[str, Any]) -> list[tuple[str, Path]]:
    """The folders a saved or proposed sandbox declares, in a fixed order."""
    found: list[tuple[str, Path]] = []
    if config.get("vault"):
        found.append(("vault", Path(config["vault"]["path"])))
    files = config.get("files") or {}
    for kind in ("inputs", "outputs"):
        if files.get(kind):
            found.append((kind, Path(files[kind])))
    return found


def file_kinds(config: dict[str, Any]) -> list[str]:
    """The file folders a saved or proposed sandbox configures."""
    files = config.get("files") or {}
    return [kind for kind in ("inputs", "outputs") if files.get(kind)]


def applied_files(config: dict[str, Any]) -> dict[str, str]:
    """The guest mount point of each file folder a sandbox configures.

    Doctor runs inside the sandbox, so it checks mount points, not host paths.
    """
    return {kind: str(FOLDERS[kind]["mount"]) for kind in file_kinds(config)}


def lima_mount(path: Path, kind: str = "vault") -> dict[str, Any]:
    spec = FOLDERS[kind]
    # Mapped ownership keeps separate worker UIDs from changing host ownership.
    mount: dict[str, Any] = {
        "location": str(path),
        "mountPoint": str(spec["mount"]),
        "writable": spec["writable"],
        "9p": {"securityModel": "mapped-xattr"},
    }
    if not spec["writable"]:
        # A read-only share may cache pages, so a file the operator replaces on
        # the host could be read stale. Mapping the cache keeps inputs fresh.
        mount["9p"]["cache"] = "mmap"
    return mount


def lima_edits(live: dict[str, Any], folders: object) -> list[str]:
    paths = mounts(folders)
    if paths and live.get("mountType") != "9p":
        if live.get("mounts"):
            raise RuntimeError(
                "The shared folders need 9p. Convert the other Lima mounts first."
            )
    mounts_live = live.get("mounts") or []
    shared = {str(FOLDERS[kind]["mount"]) for kind in KINDS}
    other_mounts = [
        mount for mount in mounts_live if mount.get("mountPoint") not in shared
    ]
    desired = other_mounts + [lima_mount(path, kind) for kind, path in paths]
    edits = [f".mounts = {json.dumps(desired)}"] if mounts_live != desired else []
    if paths and live.get("mountType") != "9p":
        edits.append('.mountType = "9p"')
    return edits


def settings(value: object, directory: Path) -> dict[str, Any]:
    if value is None:
        return {}
    configured = mapping(value, {"path"}, "vault")
    return {
        "vault": {"path": file_ref(configured.get("path"), directory, "vault.path")}
    }


def files_settings(value: object, directory: Path) -> dict[str, Any]:
    """Read the `files:` block. Either folder may be omitted; both must exist."""
    if value is None:
        return {}
    configured = mapping(value, {"inputs", "outputs"}, "files")
    return {
        "files": {
            kind: file_ref(configured.get(kind), directory, f"files.{kind}")
            for kind in ("inputs", "outputs")
            if configured.get(kind) is not None
        }
    }


def host_path(config: dict[str, Any], state: Path) -> Path | None:
    if "vault" not in config:
        return None
    return _dedicated("vault", Path(config["vault"]["path"]), state)


def _dedicated(kind: str, requested: Path, state: Path) -> Path:
    """Resolve one declared folder and refuse a folder that is not ours to mount."""
    label = LABELS[kind]
    mine = {
        "vault": "The external vault",
        "inputs": "The inputs folder",
        "outputs": "The outputs folder",
    }
    folder = requested.resolve()
    home = Path.home().resolve()
    registry = state.resolve()
    if home.is_relative_to(folder):
        raise ValueError(f"{label} must be a dedicated directory.")
    if folder.is_relative_to(registry) or registry.is_relative_to(folder):
        raise ValueError(f"Keep {label} outside Campo's sandbox state directory.")
    if not folder.is_dir():
        raise RuntimeError(f"{mine[kind]} is missing: {requested}")
    if FOLDERS[kind]["writable"]:
        if not os.access(folder, os.R_OK | os.W_OK | os.X_OK):
            raise RuntimeError(f"{mine[kind]} is not writable: {requested}")
    elif not os.access(folder, os.R_OK | os.X_OK):
        raise RuntimeError(f"{mine[kind]} is not readable: {requested}")
    return folder


def folders(config: dict[str, Any], state: Path) -> list[tuple[str, Path]]:
    """Validate every folder a sandbox declares and return them resolved.

    A sandbox may not nest one of its own folders inside another, because the
    writable side would then reach the read-only side.
    """
    resolved = [
        (kind, _dedicated(kind, requested, state))
        for kind, requested in declared(config)
    ]
    for index, (kind, folder) in enumerate(resolved):
        for other_kind, other in resolved[index + 1 :]:
            if folder.is_relative_to(other) or other.is_relative_to(folder):
                raise ValueError(
                    f"{LABELS[kind]} and {LABELS[other_kind]} must be separate "
                    "directories."
                )
    return resolved


def _overlap(kind: str, other_kind: str, other: str) -> str:
    name = other.removeprefix("campo-")
    if kind == other_kind == "vault":
        return (
            f"Sandbox {name} already mounts this vault. Detach it there or give "
            "each sandbox its own vault directory."
        )
    if kind == other_kind:
        what = LABELS[kind]
    else:
        what = f"{LABELS[kind]} and {LABELS[other_kind]}"
    return (
        f"Sandbox {name} already uses a writable folder under this path, so "
        f"{what} cannot overlap it. Give each sandbox its own folder, or share "
        "files read-only through files.inputs."
    )


def require_mounts(paths: list[tuple[str, Path]], state: Path, sandbox: str) -> None:
    """Refuse a folder another sandbox on this host already claims.

    Read-only folders may be shared with read-only folders. Anything writable is
    exclusive, because two sandboxes writing one host directory see each other's
    files.
    """
    from control_plane.sandbox.cli import SANDBOX_NAME

    for record in state.glob("campo-*.json"):
        match = re.fullmatch(rf"(campo-{SANDBOX_NAME})(\.pending)?\.json", record.name)
        if match is None or match[1] == sandbox or not record.is_file():
            continue
        other = match[1]
        saved = json.loads(record.read_text())
        if match[2]:
            saved = saved.get("target", {})
        for kind, folder in paths:
            for other_kind, claimed in declared(saved):
                if not (
                    folder.is_relative_to(claimed) or claimed.is_relative_to(folder)
                ):
                    continue
                if FOLDERS[kind]["writable"] or FOLDERS[other_kind]["writable"]:
                    raise ValueError(_overlap(kind, other_kind, other))


def require_exclusive(folder: Path, state: Path, sandbox: str) -> None:
    """Refuse a vault folder that another sandbox on this host already mounts."""
    require_mounts([("vault", folder)], state, sandbox)


def require_mount() -> None:
    if not EXTERNAL_MOUNT.is_mount():
        raise RuntimeError("The external vault is not mounted. Check vault.path.")


def require_mounted(folders: list[tuple[str, Path]]) -> None:
    """Check each mounted folder is present in the guest before writing to it."""
    for kind, _ in folders:
        mount = FOLDERS[kind]["mount"]
        if not mount.is_mount():
            raise RuntimeError(
                f"{LABELS[kind]} is configured but not mounted. Check the "
                "sandbox configuration and restart it."
            )


def worker_path(state: Path, inventory: dict[str, Any]) -> Path | None:
    if not inventory.get("stack_shared_vault"):
        return None
    if inventory.get("stack_shared_vault_mount"):
        require_mount()
        return EXTERNAL_MOUNT
    return state / "knowledge/vault"


def worker_paths(state: Path, inventory: dict[str, Any]) -> list[tuple[str, Path]]:
    """Every folder this guest must bind into its workers.

    Workers never see the host path of a folder: they bind the guest mount
    point, which is what the lead's inventory recorded.
    """
    found: list[tuple[str, Path]] = []
    path = worker_path(state, inventory)
    if path is not None:
        found.append(("vault", path))
    for kind in ("inputs", "outputs", "staging"):
        source = inventory.get(f"stack_files_{kind}")
        if source:
            found.append((kind, Path(source)))
    return found


def set_inventory(
    inventory: dict[str, Any], external: bool, files: Iterable[str] = ()
) -> None:
    """Record on the guest inventory which folders to bind into its workers.

    `files` is the set of file folders the operator configured; each becomes
    the guest mount point, exactly as the vault does.
    """
    inventory["stack_shared_vault"] = True
    if external:
        inventory["stack_shared_vault_mount"] = str(EXTERNAL_MOUNT)
    else:
        inventory.pop("stack_shared_vault_mount", None)
    for kind in files:
        inventory[f"stack_files_{kind}"] = str(FOLDERS[kind]["mount"])


def open_outputs(mount: Path | None = None) -> None:
    """Let every worker write the outputs folder, and keep their files apart.

    Workers run as different user IDs than the one that creates the folder, so
    the guest mount needs the world-writable mode and the sticky bit the host
    path gets. A mount that refuses the change stays usable: the operator can
    set the mode on the host folder instead.
    """
    folder = mount if mount is not None else FOLDERS["outputs"]["mount"]
    try:
        folder.chmod(0o1777)
    except OSError:
        pass


def set_requested_inventory(vars_: dict[str, Any], request: dict[str, Any]) -> None:
    """Set shared-folder inventory from a guest operation's request."""
    set_inventory(vars_, request.get("external_vault", False), file_kinds(request))
    set_staging_inventory(vars_, request)


def output_home(worker: str) -> str:
    """The outputs folder one worker writes to; see docs/sandbox.md.

    Workers run as different user IDs with umask 022, so a folder one worker
    creates is read-only to the rest. Each worker gets its own folder instead
    of a shared one that only some could write.
    """
    return f"{FOLDERS['outputs']['worker']}/{worker}"


def research_vault(config: dict[str, Any]) -> str:
    return str(config.get("network_zones", {}).get("research", {}).get("vault", "none"))


def set_staging_inventory(vars_: dict[str, Any], config: dict[str, Any]) -> None:
    if "network_zones" in config:
        vars_["stack_files_staging"] = str(
            Path(vars_["stack_root"]) / FOLDERS["staging"]["mount"]
        )
    else:
        vars_.pop("stack_files_staging", None)


def bind_worker(
    service: dict[str, Any],
    folders: object,
    worker: str | None = None,
    *,
    zone: str = "private",
    research_vault: str = "none",
) -> None:
    """Replace Campo's shared mounts for one worker, keeping its profile store."""
    if zone not in ("private", "research"):
        raise ValueError(f"Unknown worker zone: {zone}")
    targets = {spec["worker"] for spec in FOLDERS.values()}
    service["volumes"] = [
        bind
        for bind in service["volumes"]
        if (bind.split(":")[1] if isinstance(bind, str) else bind["target"])
        not in targets
    ]
    environment = service["environment"]
    attached = set()
    roots = [WRITE_ROOT_BASE]
    for kind, path in mounts(folders):
        if zone == "research" and not (
            kind == "staging" or (kind == "vault" and research_vault == "read-only")
        ):
            continue
        spec = FOLDERS[kind]
        attached.add(kind)
        environment[spec["env"]] = spec["worker"]
        writable = spec["writable"] and (zone == "research") == (kind == "staging")
        if writable:
            roots.append(spec["worker"])
        if kind == "staging":
            # Do not let Docker silently create a missing source as root.
            service["volumes"].append(
                {
                    "type": "bind",
                    "source": str(path),
                    "target": spec["worker"],
                    "read_only": not writable,
                    "bind": {"create_host_path": False},
                }
            )
        else:
            mode = "" if writable else ":ro"
            service["volumes"].append(f"{path}:{spec['worker']}{mode}")
    for kind in FOLDERS.keys() - attached:
        environment.pop(FOLDERS[kind]["env"], None)
    if worker and "outputs" in attached:
        environment[OUTPUT_HOME_ENV] = output_home(worker)
    else:
        environment.pop(OUTPUT_HOME_ENV, None)
    if len(roots) > 1:
        environment["HERMES_WRITE_SAFE_ROOT"] = ":".join(roots)
    else:
        environment.pop("HERMES_WRITE_SAFE_ROOT", None)


def update_workers(
    file: Path, workers: list[str], folders: object, *, research_vault: str = "none"
) -> None:
    if workers:
        overlay = json.loads(file.read_text())
        for worker in workers:
            service = overlay["services"][worker]
            zone = service.get("labels", {}).get(ZONE_LABEL, "private")
            bind_worker(
                service, folders, worker, zone=zone, research_vault=research_vault
            )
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
