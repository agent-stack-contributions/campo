"""Rollback helpers and volume removal for a retired sandbox slot."""

import json
import os
import subprocess
import sys
import time
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from control_plane.sandbox import install_time, settings, team

# Docker stops each container with its own 10 s grace period; a research slot
# has four containers (worker, Dashboard and two relay halves), so allow twice
# the install wait before treating a teardown as stuck.
TEARDOWN_SECONDS = install_time.OVERHEAD * 2

# Paperclip reads the slot list and then books a port in one short database
# transaction. Wait this long after withdrawing a slot so that a booking that read
# the old list shows up before the check. If a booking ever takes longer, the
# teardown could delete the slot of a new worker.
CLAIM_SECONDS = 5

Snapshot = dict[Path, tuple[bytes, int] | None]


def snapshot(paths: Iterable[Path]) -> Snapshot:
    """Save each file and mode so a refused teardown can put it back."""
    saved: Snapshot = {}
    for path in paths:
        saved[path] = (
            (path.read_bytes(), path.stat().st_mode & 0o777) if path.is_file() else None
        )
    return saved


def restore(saved: Snapshot) -> None:
    """Atomically put saved files back."""
    for path, value in saved.items():
        if value is None:
            path.unlink(missing_ok=True)
            continue
        text, mode = value
        temporary = path.with_name(f".{path.name}.restore")
        temporary.unlink(missing_ok=True)
        try:
            # Create the temporary file at 0600 and widen it only after the
            # write, so a secret is never readable by other users even briefly.
            descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(descriptor, "wb") as handle:
                os.fchmod(handle.fileno(), 0o600)
                handle.write(text)
                os.fchmod(handle.fileno(), mode)
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def slot_uid(row: dict[str, object]) -> int | None:
    """The user ID a saved runtime or hire-policy slot entry reserves."""
    name = Path(str(row.get("adminTokenFile", ""))).name
    suffix = name.removeprefix("dashboard-")
    return int(suffix) if suffix.isdecimal() else None


def slot_ports(entry: dict[str, Any]) -> tuple[int, int]:
    """The gateway and Dashboard ports saved in a retirement ledger entry."""
    slot = entry["slot"]
    if not isinstance(slot, dict):
        raise RuntimeError("The retirement ledger entry has no slot.")
    return int(slot["port"]), int(urlsplit(str(slot["adminUrl"])).port or 0)


def withdraw(
    directory: Path, entry: dict[str, Any], in_use: Callable[[int], bool]
) -> None:
    """Take a retired slot off the hire list, then refuse if a new worker has it.

    Paperclip treats the port as free as soon as the old agent is terminated, so a
    hire can claim the slot before its teardown starts or after one failed.
    """
    uid = int(str(entry["uid"]))
    registry_path, policy_path = directory / team.REGISTRY, directory / team.POLICY
    saved = snapshot((registry_path, policy_path))
    try:
        registered = team.entries(directory, team.REGISTRY)
        kept = [row for row in registered if slot_uid(row) != uid]
        settings.atomic_json(registry_path, kept)
        if policy_path.is_file():
            policy = json.loads(policy_path.read_text())
            policy["slots"] = [
                row for row in policy.get("slots", []) if slot_uid(row) != uid
            ]
            settings.atomic_json(policy_path, policy)
        time.sleep(CLAIM_SECONDS)
        claimed = in_use(slot_ports(entry)[0])
    except BaseException:
        restore(saved)
        raise
    if claimed:
        restore(saved)
        offered = team.entries(directory, team.REGISTRY) + team.entries(
            directory, team.POLICY
        )
        if all(slot_uid(row) != uid for row in offered):
            # An earlier try was killed after it took the slot off the list. The
            # new worker needs it back for its Dashboard and its own removal.
            registered = team.entries(directory, team.REGISTRY)
            settings.atomic_json(registry_path, [*registered, entry["slot"]])
        raise RuntimeError(
            f"a new worker already uses slot-{uid}, so Campo deleted nothing. "
            "The slot goes away when that worker is removed."
        )


def remove_containers(project: str, names: list[str]) -> None:
    """Stop and remove a slot's containers, found by their Compose labels.

    `docker compose rm` needs the service in the saved Compose file, which an apply
    after a failed teardown no longer lists. The labels stay on the container.
    """
    listed = subprocess.run(  # noqa: S603 -- fixed Docker query for this project
        [  # noqa: S607 -- fixed Docker executable
            "docker",
            "ps",
            "--all",
            "--filter",
            f"label=com.docker.compose.project={project}",
            "--format",
            '{{.ID}} {{.Label "com.docker.compose.service"}}',
        ],
        check=True,
        capture_output=True,
        text=True,
        timeout=install_time.OVERHEAD,
    )
    rows = [line.split() for line in (listed.stdout or "").splitlines()]
    containers = [row[0] for row in rows if row[1:] and row[1] in names]
    # Stop first so a worker can end its processes within Docker's grace period.
    for action in ("stop", "rm") if containers else ():
        subprocess.run(  # noqa: S603 -- fixed Docker subcommands and listed IDs
            ["docker", action, *containers],  # noqa: S607 -- fixed Docker executable
            check=True,
            stdout=sys.stderr,
            stderr=sys.stderr,
            timeout=TEARDOWN_SECONDS,
        )


def discard_containers(project: str, names: list[str]) -> None:
    """Remove a failed new slot's containers without hiding why the hire failed."""
    try:
        remove_containers(project, names)
    except (OSError, subprocess.SubprocessError) as error:
        print(f"Could not remove {names[0]} containers: {error}", file=sys.stderr)


def remove_volumes(names: list[str]) -> None:
    """Remove the named Docker volumes, allowing a volume already gone.

    `docker volume rm` reports a missing volume as an error, which is normal
    on a re-run. Any other failure, such as `volume is in use`, is real and
    must stop the teardown.
    """
    for name in names:
        result = subprocess.run(  # noqa: S603 -- fixed Docker subcommand and slot name
            ["docker", "volume", "rm", name],  # noqa: S607 -- fixed Docker executable
            check=False,
            capture_output=True,
            text=True,
            timeout=install_time.OVERHEAD,
        )
        message = (result.stderr or result.stdout or "").strip()
        # One call per volume, so a missing volume does not hide a failure on
        # another name, and `in use` is never mistaken for `already gone`.
        if result.returncode != 0 and "no such volume" not in message.lower():
            raise RuntimeError(f"Cannot remove volume {name}: {message}")
