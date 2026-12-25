"""What a sealed prepared disk must satisfy before it can back a VM."""

import hashlib
import json
import subprocess
from pathlib import Path


def seal_digest(disk: Path) -> str:
    digest = disk.with_suffix(disk.suffix + ".sha256").read_text().split()[0]
    with disk.open("rb") as stream:
        actual = hashlib.file_digest(stream, "sha256").hexdigest()
    if actual != digest:
        raise ValueError("The prepared disk does not match its SHA-256 file.")
    return actual


def check_disk(disk: Path, max_gib: int | None = None) -> None:
    """Refuse a disk that can't be the base of a VM overlay."""
    disk_info = json.loads(
        subprocess.run(  # noqa: S603 -- fixed tool and arguments, no shell
            ["qemu-img", "info", "--output=json", str(disk)],  # noqa: S607
            check=True,
            stdout=subprocess.PIPE,
            text=True,
            # `info` should take seconds; 180 matches testenv.run and ends a hung call.
            # Past it, apply keeps the old VM and `runner create` fails. Before
            # lowering it, time `info` on the largest sealed disk on a slow host.
            timeout=180,
        ).stdout
    )
    if not (
        isinstance(disk_info, dict)
        and isinstance(disk_info.get("format"), str)
        and type(disk_info.get("virtual-size")) is int  # A JSON true is not a size.
        and disk_info["virtual-size"] >= 0
    ):
        raise ValueError(f"qemu-img info gave unexpected output for {disk}.")
    if disk_info["format"] != "qcow2" or "backing-filename" in disk_info:
        raise ValueError("Use a standalone sealed Campo qcow2 disk.")
    if max_gib is not None and disk_info["virtual-size"] > max_gib * 2**30:
        raise ValueError(f"Use a sealed disk of at most {max_gib} GiB for this VM.")
