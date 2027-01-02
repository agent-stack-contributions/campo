"""Choose safe Hermes container user and group IDs."""

import os
from pathlib import Path

# Linux container user-ID mapping excludes UID/GID 0 (never drop into root inside
# Hermes) and stops at 65534 (`nobody` / common subuid ceiling). If the host
# operator's ID falls outside 1..65534, `profile_host_ids` returns None so
# Compose omits HERMES_UID/HERMES_GID; operators on high-UID directory accounts
# must verify bind-mount ownership to avoid locking out profile state files.
MIN_CONTAINER_ID = 1
MAX_CONTAINER_ID = 65534


def profile_host_ids(profile_dir: Path) -> tuple[int, int] | None:
    if profile_dir.exists():
        info = profile_dir.stat()
        uid, gid = info.st_uid, info.st_gid
    else:
        uid, gid = os.getuid(), os.getgid()
    if (
        MIN_CONTAINER_ID <= uid <= MAX_CONTAINER_ID
        and MIN_CONTAINER_ID <= gid <= MAX_CONTAINER_ID
    ):
        return uid, gid
    return None
