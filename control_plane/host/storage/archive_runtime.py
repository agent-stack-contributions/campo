"""Standalone worker sent over stdin to the profile interpreter. No Campo imports."""

import hashlib
import importlib
import json
import os
import signal
import sqlite3
import stat
import sys
import time
from bisect import bisect_left
from contextlib import ExitStack, closing
from dataclasses import dataclass
from pathlib import Path
from typing import Any


@dataclass
class Entry:
    directory: int
    ref: str
    info: os.stat_result
    referenced: bool = False

    @property
    def name(self) -> str:
        return self.ref.rsplit("/", 1)[1]

    def unchanged(self, current: os.stat_result) -> bool:
        return (
            os.path.samestat(self.info, current)
            and current.st_mtime_ns == self.info.st_mtime_ns
            and current.st_ctime_ns == self.info.st_ctime_ns
            and current.st_size == self.info.st_size
            and stat.S_ISREG(current.st_mode)
        )


def directory(
    stack: ExitStack, parent: int | None, name: str, *, owned: bool = True
) -> int:
    fd = os.open(name, os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    stack.callback(os.close, fd)
    if owned and os.fstat(fd).st_uid != os.geteuid():
        raise PermissionError
    return fd


def inventory(
    stack: ExitStack, home: Path, expected: list[int], entries: list[Entry]
) -> None:
    if not home.is_absolute() or ".." in home.parts or home == Path("/"):
        raise PermissionError
    root = directory(stack, None, "/", owned=False)
    for index, name in enumerate(home.parts[1:], 1):
        root = directory(stack, root, name, owned=index == len(home.parts) - 1)
    info = os.fstat(root)
    if expected != [info.st_dev, info.st_ino]:
        raise PermissionError
    try:
        cache = directory(stack, root, "cache")
    except FileNotFoundError:
        return
    for folder in ("pruned", "spillover"):
        try:
            fd = directory(stack, cache, folder)
        except FileNotFoundError:
            continue
        for name in os.listdir(fd):
            info = os.stat(name, dir_fd=fd, follow_symlinks=False)
            if stat.S_ISREG(info.st_mode):
                entries.append(Entry(fd, f"cache/{folder}/{name}", info))


def references(home: Path) -> set[str]:
    db = home / "state.db"
    before = db.lstat()
    if (
        not stat.S_ISREG(before.st_mode)
        or before.st_uid != os.geteuid()
        or not before.st_size
    ):
        raise PermissionError
    # The Hermes query alone may not visit a corrupt page elsewhere in the DB.
    with closing(
        sqlite3.connect(db.as_uri() + "?mode=rw", uri=True, timeout=0)
    ) as conn:
        # Even a WAL writer permits reads. Probe for contention without waiting
        # or holding a write reservation across the expensive scans.
        conn.execute("BEGIN IMMEDIATE")
        conn.rollback()
        if conn.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
            raise ValueError
        reader = importlib.import_module("tools.tool_result_storage")
        refs = reader.referenced_archive_refs(home)
    if type(refs) is not set or not all(
        isinstance(ref, str) and ref.startswith(("cache/pruned/", "cache/spillover/"))
        for ref in refs
    ):
        raise ValueError
    if not os.path.samestat(before, db.lstat()):
        raise PermissionError
    return refs


def unique(entries: list[Entry], refs: set[str]) -> list[Entry]:
    seen: dict[tuple[int, int], Entry] = {}
    pointers = sorted(refs)
    for entry in entries:
        info = entry.info
        item = seen.setdefault((info.st_dev, info.st_ino), entry)
        # Hermes can absorb Markdown or adjacent prose into a pointer. All
        # matches share a prefix, so only the first possible match matters.
        pos = bisect_left(pointers, entry.ref)
        item.referenced |= pos < len(pointers) and pointers[pos].startswith(entry.ref)
    return sorted(seen.values(), key=lambda item: (item.info.st_mtime_ns, item.ref))


def digest(entry: Entry, deadline: float) -> bytes:
    # Stop before opening the file so an expired budget never reads another MiB
    # or misses zero-byte archives that exit the read loop immediately.
    if time.monotonic() >= deadline:
        raise TimeoutError
    fd = os.open(
        entry.name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=entry.directory
    )
    with os.fdopen(fd, "rb") as stream:
        if not entry.unchanged(os.fstat(fd)):
            raise OSError
        result = hashlib.sha256()
        while block := stream.read(1024 * 1024):
            if time.monotonic() >= deadline:
                raise TimeoutError
            result.update(block)
        if not entry.unchanged(os.fstat(fd)):
            raise OSError
        return result.digest()


def measure(items: list[Entry], deadline: float, known: bool) -> dict[str, Any]:
    groups: dict[bytes, bool] = {}
    duplicate = referenced = 0
    partial = not known
    for item in items:
        try:
            key = digest(item, deadline)
        except OSError:
            partial = True
            break
        if key in groups:
            duplicate += item.info.st_size
            # Extra referenced copies beyond one retained original per group.
            if groups[key] and item.referenced:
                referenced += item.info.st_size
        groups[key] = groups.get(key, False) or item.referenced
    return {
        "bytes": duplicate,
        "referenced_bytes": referenced if known else None,
        "partial": partial,
    }


def remove(item: Entry, cutoff: int) -> str:
    current = os.stat(item.name, dir_fd=item.directory, follow_symlinks=False)
    if (
        not item.unchanged(current)
        or current.st_mtime_ns > cutoff
        or current.st_nlink != 1
    ):
        return "changed"
    os.unlink(item.name, dir_fd=item.directory)
    return "removed"


def count(report: dict[str, Any], label: str, size: int) -> None:
    bucket = report.setdefault(label, {"files": 0, "bytes": 0})
    bucket["files"] += 1
    bucket["bytes"] += size


def process(
    items: list[Entry], cutoff: int, options: dict[str, Any], report: dict[str, Any]
) -> None:
    left = options["max_deletions"]
    for item in items:
        if item.info.st_mtime_ns > cutoff:
            reason = "young"
        elif item.referenced:
            reason = "referenced"
        elif item.info.st_nlink != 1 or item.info.st_uid != os.geteuid():
            reason = "shared_or_foreign"
        elif not left:
            reason = "cap"
        elif not options["apply"]:
            reason = "would_remove"
            left -= 1
        else:
            try:
                reason = remove(item, cutoff)
            except OSError:
                report["errors"].append("unlink or recheck failed")
                reason = "error"
            if reason == "removed":
                left -= 1
        if reason == "removed":
            count(report, reason, item.info.st_size)
        else:
            count(report["kept"], reason, item.info.st_size)


def sweep(home: Path, options: dict[str, Any]) -> dict[str, Any]:
    # Reserve 25% of the timeout so reference checking, unlink, and JSON report
    # output still finish before SIGALRM interrupts the worker mid-deletion.
    # Raising this fraction risks cutting off unlinks or losing the final report.
    deadline = time.monotonic() + options["timeout_seconds"] * 0.75
    # Re-clamp to 24h in the standalone worker as defense in depth against direct
    # invocation or drifted callers bypassing parse_archives; relaxing it risks
    # deleting archives still active in an in-flight Hermes run.
    cutoff = time.time_ns() - max(24, options["min_age_hours"]) * 3600_000_000_000
    entries: list[Entry] = []
    report: dict[str, Any] = {
        "scanned": {"files": 0, "bytes": 0},
        "removed": {"files": 0, "bytes": 0},
        "kept": {},
        "errors": [],
    }
    with ExitStack() as stack:
        phase = "unsafe directory or incomplete inventory"
        try:
            inventory(stack, home, options["identity"], entries)
            aged = any(item.info.st_mtime_ns <= cutoff for item in entries)
            phase = "missing, locked or corrupt state.db or incomplete Hermes reference scan"
            refs = references(home) if aged else set()
        except Exception as exc:
            report["errors"].append(f"{phase}: {type(exc).__name__}")
            refs = set()
            aged = False
        items = unique(entries, refs)
        for item in items:
            count(report, "scanned", item.info.st_size)
        if options["duplicates"]:
            report["duplicates"] = measure(items, deadline, aged)
        if report["errors"]:
            report["kept"]["unknown"] = report["scanned"]
        else:
            process(items, cutoff, options, report)
    return report


if __name__ == "__main__":
    args = json.loads(sys.argv[1])
    # Killing docker exec on the host does not stop the interpreter inside.
    signal.alarm(args["timeout_seconds"])
    if args.get("root"):
        sys.path.insert(0, args["root"])
        importlib.import_module("hermes_bootstrap")
    print(json.dumps(sweep(Path(os.environ["HERMES_HOME"]), args)))
