"""Check the folders a sandbox shares with the agents inside it.

`vault` describes the folders a sandbox shares with its agents; this module
inspects them the way an agent meets them. Agents run as different user IDs
than the operator, so a folder the operator can open can still deny every
agent. The checks therefore read the mode bits of the top two levels of a
folder as well as this user's own access. `./campo sandbox files` prints the
notes and `./campo sandbox doctor` runs the write probe.
"""

import os
import shutil
import stat
import struct
from pathlib import Path
from typing import Any

from control_plane.sandbox import vault
from control_plane.sandbox.doctor_result import Result

# Warn when a shared folder has less free space than this. A sandbox that
# fills this filesystem by writing outputs stops its own machine.
WORTH_WARNING = 10 * 1024**3
# The file doctor writes and removes again to prove a folder works.
PROBE = ".campo-doctor"
# Stop scanning a folder after this many entries, so a huge folder stays cheap.
SCAN = 200
# A POSIX access control list in the system.posix_acl_access extended attribute:
# a little-endian version followed by 8-byte entries of tag, permissions and
# user or group id. Reading it directly avoids depending on getfacl.
ACL_VERSION = 2
ACL_USER = 0x02
ACL_GROUP = 0x08
ACL_MASK = 0x10
# Show this many names in a warning, then count the rest.
LISTED_NAMES = 3


def _probe_create(probe: Path) -> None:
    """Create the probe file without truncating one that is already there."""
    os.close(os.open(probe, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o666))


def _attempt(folder: Path) -> str | None:
    """Try one write as the user running Campo; return the error, or None."""
    probe = folder / PROBE
    try:
        _probe_create(probe)
    except FileExistsError:
        return None
    except OSError as error:
        return str(error)
    try:
        probe.unlink()
    except OSError:  # A probe we cannot remove is still ours and is harmless.
        pass
    return None


def _acl_allows(entry: Path, wanted: int) -> bool:
    """Whether an access control list lets a named user or group read the entry.

    Mode bits only name the owner, the owning group and everyone else. An
    extended access control list can also grant read access to a named user or
    group, so a file at mode 0600 can still be readable by an agent. The list's
    mask limits those named entries, just as the kernel applies it.
    """
    try:
        raw = os.getxattr(entry, "system.posix_acl_access")
    except OSError:  # No list, or a filesystem that does not keep one.
        return False
    if len(raw) < 4 or int.from_bytes(raw[:4], "little") != ACL_VERSION:
        return False
    mask = 0o7
    named: list[int] = []
    for offset in range(4, len(raw) - 7, 8):
        tag, perms, _id = struct.unpack_from("<HHI", raw, offset)
        if tag in (ACL_USER, ACL_GROUP):
            named.append(perms)
        elif tag == ACL_MASK:
            mask = perms
    return any((perms & mask & wanted) == wanted for perms in named)


def _listed(names: list[str]) -> str:
    """Name at most three entries, then count the rest to keep a warning short."""
    shown = ", ".join(names[:LISTED_NAMES])
    rest = len(names) - LISTED_NAMES
    return f"{shown} and {rest} more" if rest > 0 else shown


def unreachable(folder: Path) -> list[str]:
    """Names in the folder's top two levels that other users cannot read.

    Hidden entries are skipped, so the probe file never shows up here. A
    directory needs other-execute to be entered and a file other-read to be
    opened; one without it denies every agent, whatever this user can do. A
    POSIX access control list that grants read to a named user or group also
    reaches them, so it clears the entry.
    """
    blocked: list[str] = []
    queue = [(folder, 1)]
    seen = 0
    while queue and seen < SCAN:
        where, depth = queue.pop(0)
        try:
            entries = sorted(where.iterdir())
        except OSError:
            blocked.append(str(where))
            continue
        for entry in entries:
            if seen >= SCAN:
                break
            if entry.name.startswith("."):
                continue
            seen += 1
            try:
                info = entry.stat()
            except OSError:
                blocked.append(f"{entry.name} (a link that does not resolve)")
                continue
            wanted = 0o005 if stat.S_ISDIR(info.st_mode) else 0o004
            readable = stat.S_IMODE(info.st_mode) & wanted == wanted or _acl_allows(
                entry, wanted
            )
            if not readable:
                blocked.append(entry.name)
            elif stat.S_ISDIR(info.st_mode) and depth < 2:
                queue.append((entry, depth + 1))
    return blocked


def notes(kind: str, path: Path, state: Path) -> list[str]:
    """Plain-English notes about one shared folder, for the files command."""
    spec = vault.FOLDERS[kind]
    if not path.is_dir():
        return [f"warning: {path} is missing. Create it before applying."]
    lines: list[str] = []
    access = os.R_OK | os.X_OK | (os.W_OK if spec["writable"] else 0)
    if not os.access(path, access):
        lines.append(f"warning: {path} is not readable and writable here.")
    blocked = unreachable(path)
    if blocked:
        lines.append(
            "warning: agents run as other users and cannot read "
            f"{_listed(blocked)}. Let them in: chmod o+r on files and o+rx "
            "on directories."
        )
    free = shutil.disk_usage(path).free
    if free < WORTH_WARNING:
        lines.append(f"warning: only {free // 1024**2} MiB free on this filesystem.")
    else:
        lines.append(f"{free // 1024**3} GiB free")
    if state.is_dir() and os.stat(path).st_dev == os.stat(state).st_dev:
        lines.append(
            "shares a filesystem with the sandbox state, so filling it "
            "can stop the sandbox."
        )
    return lines


def check(kind: str, path: Path) -> Result:
    """Probe one folder the way an agent uses it.

    Inputs must refuse writes and outputs must accept them. Reading the mode
    bits first covers the entries a write probe never reaches, such as a file
    the operator left at mode 0600 inside a writable outputs folder.
    """
    spec = vault.FOLDERS[kind]
    service = f"files {kind}"
    if not path.is_dir():
        return Result(
            service,
            str(path),
            False,
            "the folder does not exist in this sandbox",
            "Create the folder on the host, then apply the sandbox again.",
        )
    blocked = unreachable(path)
    if blocked:
        return Result(
            service,
            str(path),
            False,
            f"agents cannot read {_listed(blocked)}",
            "Make every entry readable by agents: chmod o+r on files and o+rx "
            "on directories, then run doctor again.",
        )
    error = _attempt(path)
    if spec["writable"]:
        if error is not None:
            return Result(
                service,
                str(path),
                False,
                f"agents cannot write here: {error}",
                "Make the folder writable by this sandbox's user, then apply "
                "the sandbox again.",
            )
        return Result(service, str(path), True, "agents can write here")
    if error is None:
        return Result(
            service,
            str(path),
            False,
            "agents can write to a read-only folder",
            "Check that the folder is mounted read-only in the sandbox "
            "configuration and in the sandbox's mounts.",
        )
    return Result(service, str(path), True, "agents cannot write here")


def file_results(files: dict[str, Any]) -> list[Result]:
    """Check the folders this sandbox shares with its agents.

    Inputs must refuse writes; outputs must accept them. Doctor proves a folder
    by writing one short file instead of trusting a mount table.
    """
    return [
        check(kind, Path(str(files[kind])))
        for kind in ("inputs", "outputs")
        if files.get(kind)
    ]


def require_guest_mounts(mode: str, request: dict[str, Any]) -> None:
    """Check the declared mounts before applying guest changes or resuming.

    Upgrade inputs and the idle check run before the VM has its new mount, so a
    request that declares folders waits for them. A resume starts a stopped
    sandbox whose mounts are already in place, so it only reopens the outputs
    folder, which workers who run as other users need to write to.
    """
    if mode in {"install", "upgrade", "model", "resume", "vault"}:
        declared = list(vault.declared(request)) if mode != "resume" else []
        if request.get("external_vault") and not any(
            kind == "vault" for kind, _ in declared
        ):
            declared.insert(0, ("vault", vault.EXTERNAL_MOUNT))
        if declared:
            vault.require_mounted(declared)
    if "outputs" in vault.file_kinds(request):
        vault.open_outputs()
