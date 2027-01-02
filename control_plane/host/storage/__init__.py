"""Read-only storage checks for the host state filesystem and Hermes homes."""

from __future__ import annotations

import os
import shutil
import stat
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

from control_plane.common.constants import CheckResult

if TYPE_CHECKING:
    from control_plane.host.config import HostConfig

# Leave room for bursts of scratch writes without reserving a fixed share of large disks.
_LOW_BYTES = 5 * 1024**3
_SCRATCH = Path("cache/scratch")
_PURPOSES = (
    "dumps",
    "scratch",
    "archives",
    "caches",
    "checkouts",
    "sessions/state",
    "memories/skills",
    "other",
)


def _purpose(path: Path) -> str:
    if path.parent == Path("sessions") and path.match("request_dump_*.json"):
        return "dumps"
    if path.is_relative_to(_SCRATCH):
        return "scratch"
    top = path.parts[0]
    if path.parts[:2] in (("cache", "spillover"), ("cache", "pruned")):
        return "archives"
    if top in ("cache", ".cache"):
        return "caches"
    if top in ("checkouts", "workspaces", "repos"):
        return "checkouts"
    if top in ("sessions", "state") or top.startswith("state.db"):
        return "sessions/state"
    if top in ("memories", "skills"):
        return "memories/skills"
    return "other"


@dataclass
class _Usage:
    sizes: dict[str, int] = field(default_factory=lambda: dict.fromkeys(_PURPOSES, 0))
    idle: int = 0
    prune: str = "unknown"

    def detail(self) -> str:
        sizes = ", ".join(f"{key}={value}" for key, value in self.sizes.items())
        return (
            f"bytes: {sizes}, idle scratch={self.idle}; last prune attempt={self.prune}"
        )

    def scan(self, fd: int, path: Path, cutoff: float, checkout: bool = False) -> float:
        """Return newest write, so a busy scratch entry counts as active in full."""
        newest = os.fstat(fd).st_mtime
        names = os.listdir(fd)
        checkout = checkout or (
            bool(path.parts) and ".git" in names and _purpose(path) == "other"
        )
        for name in names:
            child = path / name
            info = os.stat(name, dir_fd=fd, follow_symlinks=False)
            if stat.S_ISLNK(info.st_mode) and child in (_SCRATCH.parent, _SCRATCH):
                raise OSError("cannot measure scratch through a symlink")
            # Other links contribute their own mtime but no target bytes.
            before = self.sizes["scratch"]
            modified = info.st_mtime
            if stat.S_ISDIR(info.st_mode):
                # Anchor each open to its parent even if a worker swaps in a link.
                sub = os.open(name, os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                try:
                    modified = self.scan(sub, child, cutoff, checkout)
                finally:
                    os.close(sub)
            elif stat.S_ISREG(info.st_mode):
                purpose = "checkouts" if checkout else _purpose(child)
                self.sizes[purpose] += info.st_size
                if child == _SCRATCH / ".last_prune":
                    self.prune = datetime.fromtimestamp(modified, UTC).isoformat()
                    continue
            if path == _SCRATCH and modified < cutoff:
                self.idle += self.sizes["scratch"] - before
            newest = max(newest, modified)
        return newest


def _measure(root: Path, cutoff: float) -> _Usage | None:
    usage = _Usage()
    try:
        fd = os.open(root, os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            usage.scan(fd, Path(), cutoff)
        finally:
            os.close(fd)
    except (OSError, RecursionError, OverflowError, ValueError):
        # Never rank a partial total alongside complete homes.
        return None
    return usage


def _disk_check(state: Path, totals: list[tuple[int, str]]) -> CheckResult:
    try:
        free = shutil.disk_usage(state).free
    except OSError:
        return CheckResult("storage", "free disk", True, "not measured", skipped=True)
    low = free < _LOW_BYTES
    detail = f"{free} bytes free on state filesystem"
    if low:
        largest = ", ".join(
            f"{name} ({size} bytes)" for size, name in sorted(totals, reverse=True)[:3]
        )
        detail += f" (below 5 GiB); largest measured profiles: {largest or 'unknown'}"
    return CheckResult("storage", "free disk", True, detail, warning=low)


def doctor_storage(config: HostConfig) -> list[CheckResult]:
    """Measure configured homes, not Docker volumes outside the host state tree."""
    results = []
    totals = []
    # Treat scratch untouched for 24 hours as idle: shorter windows can flag
    # long-running or paused overnight jobs, while longer ones delay spotting
    # stale scratch growth. Check the active scratch-pruning interval before
    # changing this threshold so doctor and pruning stay aligned.
    cutoff = time.time() - 24 * 3600
    for profile in config.hermes.profiles:
        usage = _measure(config.state_dir / "hermes" / profile.id, cutoff)
        if usage is not None:
            totals.append((sum(usage.sizes.values()), profile.id))
        results.append(
            CheckResult(
                "storage",
                profile.id,
                True,
                usage.detail() if usage else "not measured",
                skipped=usage is None,
            )
        )
    if config.hiring.enabled:
        for idx in range(1, config.hiring.slots + 1):
            results.append(
                CheckResult(
                    "storage",
                    f"hire-slot-{idx}",
                    True,
                    "Docker volume: not measured",
                    skipped=True,
                )
            )
    return [_disk_check(config.state_dir, totals), *results]
