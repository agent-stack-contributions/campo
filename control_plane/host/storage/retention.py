"""Preview or apply request dump limits without opening dump contents."""

import os
import secrets
import stat
import time
from collections.abc import Iterator
from contextlib import contextmanager
from fnmatch import fnmatchcase
from pathlib import Path

from control_plane.host.config import HostConfig
from control_plane.host.storage.policy import DumpRetention

_HOUR_NS = 3600 * 1_000_000_000
_DIR = os.O_DIRECTORY | os.O_NOFOLLOW


@contextmanager
def _sessions(home: Path) -> Iterator[int]:
    # Never resolve a link, including in the configured state directory.
    if not home.is_absolute():
        raise OSError
    fd = os.open("/", os.O_PATH | _DIR)
    try:
        for part in home.parts[1:]:
            child = os.open(part, os.O_PATH | _DIR, dir_fd=fd)
            os.close(fd)
            fd = child
        if os.fstat(fd).st_uid != os.geteuid():
            raise PermissionError
        sessions = os.open("sessions", _DIR, dir_fd=fd)
        try:
            if os.fstat(sessions).st_uid != os.geteuid():
                raise PermissionError
            yield sessions
        finally:
            os.close(sessions)
    finally:
        os.close(fd)


def _scan(fd: int) -> list[tuple[str, os.stat_result]]:
    files = []
    for name in os.listdir(fd):
        if fnmatchcase(name, "request_dump_*.json"):
            info = os.stat(name, dir_fd=fd, follow_symlinks=False)
            if stat.S_ISREG(info.st_mode):
                files.append((name, info))
    return sorted(files, key=lambda item: (item[1].st_mtime_ns, item[0]))


def _same(a: os.stat_result, b: os.stat_result) -> bool:
    return (
        os.path.samestat(a, b)
        and a.st_size == b.st_size
        and a.st_mtime_ns == b.st_mtime_ns
        and stat.S_ISREG(b.st_mode)
    )


def _remove(fd: int, name: str, info: os.stat_result) -> bool:
    # A stat followed by unlink(name) would delete a concurrent replacement.
    # Pin the inode, move the entry privately, then check what actually moved.
    pin = os.open(name, os.O_PATH | os.O_NOFOLLOW, dir_fd=fd)
    try:
        current = os.fstat(pin)
        if not _same(info, current) or current.st_ctime_ns != info.st_ctime_ns:
            return False
        return _stage(fd, name, info)
    finally:
        os.close(pin)


def _stage(fd: int, name: str, info: os.stat_result) -> bool:
    private = ".campo-retention-" + secrets.token_hex(16)
    # Keep other users from reading or replacing staged dumps. If the mode
    # changes, retest staging privacy and recovery of a replaced file.
    os.mkdir(private, 0o700, dir_fd=fd)
    stage = os.open(private, _DIR, dir_fd=fd)
    try:
        directory = os.fstat(stage)
        if (
            directory.st_uid != os.geteuid()
            or directory.st_mode & 0o077
            or os.listdir(stage)
        ):
            raise PermissionError
        os.rename(name, name, src_dir_fd=fd, dst_dir_fd=stage)
        moved = os.stat(name, dir_fd=stage, follow_symlinks=False)
        same = _same(info, moved)
        if not same:
            # Restore without overwriting a third arrival. On conflict leave
            # the entry in the private directory for manual recovery.
            os.link(name, name, src_dir_fd=stage, dst_dir_fd=fd, follow_symlinks=False)
        os.unlink(name, dir_fd=stage)
        return same
    finally:
        os.close(stage)
        os.rmdir(private, dir_fd=fd)


def _plan(fd: int, limits: DumpRetention, apply: bool) -> bool:
    files = _scan(fd)
    # Plan against the snapshot, not successful deletions: a changed file
    # must not trigger extra deletions to compensate for its old size.
    remaining = sum(info.st_size for _, info in files)
    saved = 0
    ok = True
    now = time.time_ns()
    for name, info in files:
        age = now - info.st_mtime_ns
        expired = age > limits.max_age_hours * _HOUR_NS
        action = "keep"
        if age < limits.min_age_hours * _HOUR_NS:
            reason = "minimum age"
        elif expired or remaining > limits.max_bytes:
            reason = "age limit" if expired else "size limit"
            if apply and not _remove(fd, name, info):
                action, reason, ok = "keep", "changed since scan", False
            else:
                action = "deleted" if apply else "would delete"
                saved += info.st_size
            remaining -= info.st_size
        else:
            reason = "within limits"
        print(
            f"  {name!a} {info.st_size} bytes age={age // 1_000_000_000}s: {action} ({reason})"
        )
    label = "deleted bytes" if apply else "expected bytes saved"
    print(f"  {label}: {saved}")
    return ok


def prune_dumps(config: HostConfig, apply: bool = False) -> None:
    print("apply" if apply else "dry run")
    ok = True
    for profile in config.hermes.profiles:
        print(f"{profile.id}:")
        if not profile.dump_retention:
            print("  skipped: no dump retention configured")
            continue
        try:
            with _sessions(config.state_dir / "hermes" / profile.id) as fd:
                if not _plan(fd, profile.dump_retention, apply):
                    ok = False
        except OSError:
            print("  failed: unreadable, wrong owner, unsafe path or filesystem error")
            ok = False
    if config.hiring.enabled:
        for idx in range(1, config.hiring.slots + 1):
            print(f"hire-slot-{idx}: skipped: Docker volume outside host state")
    if not ok:
        raise SystemExit(1)
