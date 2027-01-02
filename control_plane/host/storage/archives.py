"""Route archive maintenance to the interpreter that owns each profile."""

import ast
import errno
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
from contextlib import ExitStack
from dataclasses import asdict
from pathlib import Path
from typing import Any

from control_plane.host.config import HostConfig
from control_plane.host.storage.policy import ArchiveRetention


def interpreter(executable: str) -> tuple[str, str | None]:
    launcher = shutil.which(executable)
    if launcher:
        with Path(launcher).open("rb") as stream:
            line = stream.readline(512).decode("utf-8", errors="replace").strip()
        if re.fullmatch(r"#!/[^\s]+/python[0-9.]*", line) and shutil.which(line[2:]):
            return line[2:], None
        if line == "#!/bin/sh":
            # Read the pinned mint_launcher shape without running unknown wrappers.
            try:
                words = shlex.split(Path(launcher).read_text(), comments=True)
                match words:
                    case ["exec", python, "-I", "-c", script, "$@"] if (
                        Path(python).is_absolute()
                        and shutil.which(python)
                        and "--print-runtime-command" in script
                    ):
                        match_root = re.search(
                            r"^sys\.path\.insert\(0, (.+)\)$", script, re.M
                        )
                        if match_root:
                            root = ast.literal_eval(match_root[1])
                            if isinstance(root, str) and Path(root).is_absolute():
                                return python, root
            except (ValueError, SyntaxError):
                pass
    raise ValueError("cannot resolve Python from hermes.executable")


def container_command(home: Path, info: os.stat_result) -> list[str]:
    docker = shutil.which("docker")
    if not docker or not info.st_uid or not info.st_gid:
        raise ValueError("Docker missing or unsafe profile UID/GID")
    result = subprocess.run(  # noqa: S603 -- fixed compose arguments
        [
            docker,
            "compose",
            "-f",
            str(home.parent / "compose.yaml"),
            "ps",
            "--status",
            "running",
            "-q",
            f"hermes-{home.name}",
        ],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    cid = result.stdout.strip()
    if result.returncode or not re.fullmatch("[a-f0-9]{12,64}", cid):
        raise ValueError("container stopped, missing or ambiguous")
    return [
        docker,
        "exec",
        "-i",
        "--user",
        f"{info.st_uid}:{info.st_gid}",
        "--env",
        "HERMES_HOME=/opt/data",
        cid,
        "/opt/hermes/.venv/bin/python",
    ]


def _verify_compose(parent_fd: int) -> None:
    """Confirm compose.yaml is an owner-matched regular file without following links."""
    fd: int | None = None
    try:
        fd = os.open(
            "compose.yaml",
            os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW,
            dir_fd=parent_fd,
        )
        info = os.fstat(fd)
    except OSError as exc:
        raise ValueError("unsafe compose.yaml") from exc
    finally:
        if fd is not None:
            os.close(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid():
        raise ValueError("unsafe compose.yaml")


def _verified_home(home: Path, *, require_compose: bool) -> os.stat_result:
    """Walk every component from root with O_DIRECTORY | O_NOFOLLOW."""
    if not home.is_absolute() or ".." in home.parts or home == Path("/"):
        raise ValueError("unsafe profile home")
    with ExitStack() as stack:
        current = os.open("/", os.O_DIRECTORY | os.O_NOFOLLOW)
        stack.callback(os.close, current)
        parent: int | None = None
        for name in home.parts[1:]:
            parent = current
            try:
                current = os.open(name, os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=current)
            except OSError as exc:
                if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                    raise ValueError("unsafe profile home") from exc
                raise
            stack.callback(os.close, current)
        info = os.fstat(current)
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid():
            raise ValueError("unsafe profile home")
        if require_compose:
            if parent is None:
                raise ValueError("unsafe compose.yaml")
            _verify_compose(parent)
        return info


def run_profile(
    config: HostConfig,
    home: Path,
    policy: ArchiveRetention,
    apply: bool,
    duplicates: bool,
) -> dict[str, Any]:
    info = _verified_home(home, require_compose=config.hermes.runtime == "container")
    root = None
    if config.hermes.runtime == "host":
        python, root = interpreter(config.hermes.executable)
        command = [python]
    elif config.hermes.runtime == "container":
        command = container_command(home, info)
    else:
        raise ValueError("unsupported runtime")
    options = dict(
        asdict(policy),
        root=root,
        apply=apply,
        duplicates=duplicates,
        identity=[info.st_dev, info.st_ino],
    )
    result = subprocess.run(  # noqa: S603 -- isolated Python, fixed source on stdin
        [*command, "-I", "-B", "-", json.dumps(options)],
        input=Path(__file__).with_name("archive_runtime.py").read_text(),
        env={**os.environ, "HERMES_HOME": str(home)},
        capture_output=True,
        text=True,
        timeout=policy.timeout_seconds + 5,
        check=True,
    )
    report = json.loads(result.stdout)
    if not isinstance(report, dict) or "errors" not in report:
        raise ValueError("incomplete report")
    return report


def prune_archives(config: HostConfig, apply: bool, duplicates: bool) -> None:
    print("apply" if apply else "dry run")
    failed = False
    for profile in config.hermes.profiles:
        print(f"{profile.id}: archives", end=" ")
        if not profile.archive_retention:
            print("skipped: no archive retention configured")
            continue
        try:
            report = run_profile(
                config,
                config.state_dir / "hermes" / profile.id,
                profile.archive_retention,
                apply,
                duplicates,
            )
        except (
            OSError,
            subprocess.SubprocessError,
            json.JSONDecodeError,
            UnicodeError,
        ):
            print(
                "partial: home or runtime unavailable, interrupted or timed out; removal count unknown"
            )
            failed = True
        except ValueError as exc:
            print(f"skipped: {exc}")
            failed = True
        else:
            print(json.dumps(report, sort_keys=True))
            failed |= bool(report["errors"])
    if config.hiring.enabled:
        for idx in range(1, config.hiring.slots + 1):
            print(f"hire-slot-{idx}: skipped: Docker volume outside host state")
    if failed:
        raise SystemExit(1)
