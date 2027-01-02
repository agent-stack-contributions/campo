"""Validate optional per-profile host folders before host apply changes anything."""

from __future__ import annotations

import json
import os
import pwd
import re
import stat
import subprocess
from collections.abc import Iterator
from dataclasses import dataclass, fields, is_dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

# Reuse SLUG validation and the shared CheckResult for doctor.
from control_plane.common.constants import SLUG, CheckResult

if TYPE_CHECKING:
    from control_plane.host.config import HostConfig

# Bound metadata reads and queued directories during preflight. Reject larger
# trees rather than trust a partial scan. Before raising this, measure time and
# peak memory on wide trees and test refusal one entry over the limit.
SCAN_LIMIT = 100_000
PROTECTED = (
    "/etc",
    "/proc",
    "/sys",
    "/dev",
    "/run",
    "/var/run",
    "/boot",
    "/usr",
    "/root",
    "/var/lib/docker",
    "/var/lib/containerd",
    "/var/lib/containers",
)


def _mapping(value: Any, allowed: set[str], label: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError(f"{label} must be a mapping")
    if extra := sorted(set(value) - allowed):
        raise ValueError(f"{label} has unknown keys: {', '.join(extra)}")
    return value


@dataclass(frozen=True)
class ReadonlyMount:
    source: str
    target: str

    def volume(self) -> dict[str, Any]:
        return {
            "type": "bind",
            "source": self.source.replace("$", "$$"),
            "target": self.target,
            "read_only": True,
            "bind": {
                "recursive": "readonly",
                "propagation": "rprivate",
                "create_host_path": False,
            },
        }


def parse_mounts(
    data: dict[str, Any], runtime: str, label: str
) -> tuple[ReadonlyMount, ...]:
    if "readonly_mounts" not in data:
        return ()
    label += ".readonly_mounts"
    raw = data["readonly_mounts"]
    if runtime != "container" or not isinstance(raw, list):
        raise ValueError(f"{label} requires a list and runtime: container")
    result = []
    targets: set[str] = set()
    for index, item in enumerate(raw):
        key = f"{label}[{index}]"
        entry = _mapping(item, {"source", "target"}, key)
        source, target = entry.get("source"), entry.get("target")
        if (
            not isinstance(source, str)
            or not (source.startswith(("/", "~/")) or source == "~")
            or any(c in source for c in "\x00\n\r")
        ):
            raise ValueError(f"{key}.source must be an absolute path or start with ~/")
        if (
            not isinstance(target, str)
            or not target.startswith("/mnt/")
            or not SLUG.fullmatch(target[5:])
        ):
            raise ValueError(f"{key}.target must be /mnt/<slug>")
        if target in targets:
            raise ValueError(f"{key}: duplicate target {target}")
        targets.add(target)
        result.append(ReadonlyMount(source, target))
    return tuple(result)


def secret_files(value: Any) -> Iterator[Path]:
    # Compose cannot identify Campo credentials in a readable tree. Walk the
    # parsed dataclasses so optional integrations and delivery targets count
    # without maintaining a second list of providers.
    if is_dataclass(value) and not isinstance(value, type):
        for field in fields(value):
            child = getattr(value, field.name)
            if (
                isinstance(child, Path)
                and field.name.endswith("_file")
                and field.name != "routing_file"
            ):
                yield child.resolve()
            else:
                yield from secret_files(child)
    elif isinstance(value, (tuple, list, dict)):
        for child in value.values() if isinstance(value, dict) else value:
            yield from secret_files(child)


def _overlaps(a: Path, b: Path) -> bool:
    return a.is_relative_to(b) or b.is_relative_to(a)


def _check_path(source: Path, config: HostConfig) -> None:
    if source in (Path("/"), Path("/tmp").resolve(), Path("/var/tmp").resolve()):  # noqa: S108 -- denied roots
        raise ValueError("choose a dedicated subdirectory")
    operator = Path.home().resolve()
    homes = {
        operator,
        *(
            Path(u.pw_dir).resolve()
            for u in pwd.getpwall()
            if u.pw_dir.startswith("/") and u.pw_dir != "/"
        ),
    }
    for home in homes:
        if home.is_relative_to(source) or (
            source.is_relative_to(home)
            and source.relative_to(home).parts[0].startswith(".")
        ):
            raise ValueError(f"would expose a home or hidden home files: {home}")
    for name in PROTECTED:
        path = Path(name).resolve()
        if name == "/root" and operator == path and source.is_relative_to(operator):
            continue
        if _overlaps(source, path):
            raise ValueError(f"overlaps protected directory {path}")
    if _overlaps(source, config.state_dir.resolve()):
        raise ValueError("overlaps state_dir")
    if any(secret.is_relative_to(source) for secret in secret_files(config)):
        raise ValueError("contains a configured secret file")


def _mountpoints() -> Iterator[Path]:
    # Linux mountinfo includes same-device bind mounts, unlike st_dev alone.
    with Path("/proc/self/mountinfo").open(
        encoding="utf-8", errors="surrogateescape"
    ) as stream:
        for line in stream:
            encoded = line.split(" ")[4]
            yield Path(re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), encoded))


def _scan(source: Path) -> None:
    # Compose enforces read_only, bind.recursive and propagation, but even
    # a read-only bind can expose nested mounts, sockets and devices. Check
    # mountinfo and inspect entries without following symlinks before apply.
    nested = [str(p) for p in _mountpoints() if source in p.parents]
    if nested:
        raise ValueError("submounts: " + ", ".join(nested))
    device = source.stat().st_dev
    todo = [source]
    count = 0
    while todo:
        folder = todo.pop()
        with os.scandir(folder) as entries:
            for entry in entries:
                count += 1
                if count > SCAN_LIMIT:
                    raise ValueError(f"could not check more than {SCAN_LIMIT} entries")
                info = entry.stat(follow_symlinks=False)
                if info.st_dev != device:
                    raise ValueError(f"submount: {entry.path}")
                if stat.S_ISDIR(info.st_mode):
                    todo.append(Path(entry.path))
                elif not (stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode)):
                    raise ValueError(f"socket, FIFO or device node: {entry.path}")


def _docker(*args: str, document: str | None = None) -> Any:
    result = subprocess.run(  # noqa: S603 -- fixed Docker queries, no shell
        ["docker", *args],  # noqa: S607 -- operator Docker CLI
        input=document,
        text=True,
        capture_output=True,
        # Local info/config queries should finish in seconds. A stalled CLI
        # fails preflight rather than blocking apply indefinitely. Test cold
        # Compose startup and an unresponsive daemon before changing this.
        timeout=15,
        check=False,
    )
    if result.returncode:
        if result.stderr.strip():
            raise ValueError(result.stderr.strip())
        result.check_returncode()
    return json.loads(result.stdout)


def _minimum(value: str, required: tuple[int, int], label: str) -> None:
    match = re.match(r"v?(\d+)\.(\d+)", value)
    if not match or (int(match[1]), int(match[2])) < required:
        raise ValueError(
            f"requires {label} {required[0]}.{required[1]} or newer, found {value}"
        )


def _docker_root() -> Path:
    info = _docker("info", "--format", "{{json .}}")
    # Linux 5.12 added mount_setattr for recursive read-only changes;
    # Engine 25.0 added explicit recursive read-only bind support. Older
    # stacks may leave submounts writable or reject the option. Before
    # changing either floor, run the real late-submount write probe at the
    # proposed minimum and check rejection below it.
    _minimum(info["KernelVersion"], (5, 12), "Linux")
    _minimum(info["ServerVersion"], (25, 0), "Docker Engine")
    root = Path(info["DockerRootDir"])
    if not root.is_absolute():
        raise ValueError("Docker data root not available")
    # A version string alone cannot prove that Compose preserves bind options.
    volume = ReadonlyMount("/example", "/mnt/example").volume()
    probe = {"services": {"probe": {"image": "busybox", "volumes": [volume]}}}
    parsed = _docker(
        "compose",
        "-p",
        "campo-readonly-check",
        "-f",
        "-",
        "config",
        "--format",
        "json",
        document=json.dumps(probe),
    )
    actual = parsed["services"]["probe"]["volumes"][0]
    if (
        actual.get("bind", {}).get("recursive") != "readonly"
        or actual["bind"].get("propagation") != "rprivate"
        or actual["bind"].get("create_host_path")
        or not actual.get("read_only")
    ):
        raise ValueError("Compose must preserve recursive read-only binds")
    return root.resolve()


@dataclass(frozen=True)
class Finding:
    profile: str
    mount: ReadonlyMount
    resolved: Path | None
    error: str

    @property
    def detail(self) -> str:
        label = f"{self.profile}: {self.mount.source} -> {self.mount.target}"
        return f"{label}: {self.error}" if self.error else f"{label} (read-only)"


def _inspect(config: HostConfig, profile: str, mount: ReadonlyMount) -> Finding:
    try:
        source = Path(mount.source).expanduser().resolve(strict=True)
        _check_path(source, config)
        _scan(source)
    except (OSError, RuntimeError) as exc:
        return Finding(profile, mount, None, f"could not check: {exc}")
    except ValueError as exc:
        return Finding(profile, mount, None, str(exc))
    return Finding(profile, mount, source, "")


def findings(
    config: HostConfig, *, runtime: bool, applying: bool = False
) -> list[Finding]:
    rows = [
        _inspect(config, p.id, mount)
        for p in config.hermes.profiles
        for mount in p.readonly_mounts
    ]
    if not runtime or not any(not row.error for row in rows):
        return rows
    if applying and any(row.error for row in rows):
        return rows
    try:
        root = _docker_root()
    except (
        OSError,
        subprocess.SubprocessError,
        ValueError,
        KeyError,
        TypeError,
        IndexError,
        AttributeError,
        RuntimeError,
    ) as exc:
        return [
            replace(
                row,
                error=row.error
                or f"could not check Docker or recursive read-only Compose support: {exc}",
            )
            for row in rows
        ]
    return [
        replace(row, error=f"overlaps Docker data root {root}")
        if row.resolved and _overlaps(row.resolved, root)
        else row
        for row in rows
    ]


def plan(config: HostConfig) -> dict[str, Any]:
    rows = findings(config, runtime=False)
    return (
        {
            "readonly_mounts": [
                {
                    "profile": r.profile,
                    "source": r.mount.source,
                    "target": r.mount.target,
                    "ok": not r.error,
                    "detail": r.detail,
                }
                for r in rows
            ]
        }
        if rows
        else {}
    )


def doctor(config: HostConfig) -> list[CheckResult]:
    return [
        CheckResult(
            "hermes",
            "readonly_mounts",
            not r.error,
            r.detail,
            "Correct the source or Docker setup, or remove this mount and apply again."
            if r.error
            else "",
        )
        for r in findings(config, runtime=True)
    ]


def checked_config(config: HostConfig) -> HostConfig:
    rows = findings(config, runtime=True, applying=True)
    if not rows:
        return config
    errors = [row.detail for row in rows if row.error]
    if errors:
        raise ValueError("readonly_mounts:\n" + "\n".join(errors))
    # Pin the checked destination, not an operator symlink that may be retargeted.
    profiles = tuple(
        replace(
            p,
            readonly_mounts=tuple(
                replace(r.mount, source=str(r.resolved))
                for r in rows
                if r.profile == p.id
            ),
        )
        for p in config.hermes.profiles
    )
    return replace(config, hermes=replace(config.hermes, profiles=profiles))
