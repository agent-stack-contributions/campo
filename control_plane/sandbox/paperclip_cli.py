"""Stage Paperclip's published CLI and skill for offline Hermes workers."""

import os
import shutil
from pathlib import Path
from typing import Any

NAME = "paperclip-cli"
TARGET = "/opt/campo-paperclip"
COMMAND = TARGET + "/node_modules/.bin/paperclipai"


def build(image: str, destination: Path) -> None:
    from control_plane.sandbox.install import ROOT, run

    destination.mkdir(parents=True, exist_ok=True)
    destination.chmod(0o755)
    source = ROOT / "components/orchestration/paperclip/cli"
    for name in ("package.json", "pnpm-lock.yaml", "pnpm-workspace.yaml"):
        shutil.copyfile(source / name, destination / name)
    args = (
        "docker",
        "run",
        "--rm",
        "--user",
        f"{os.getuid()}:{os.getgid()}",
        "--volume",
        f"{destination}:/tool",
        "--workdir",
        "/tool",
        "--env",
        "HOME=/tmp",
        "--entrypoint",
        "sh",
        image,
    )
    run(
        *args,
        "-ec",
        "umask 022; corepack pnpm install --frozen-lockfile --ignore-scripts --prod "
        "--store-dir /tmp/pnpm-store; mkdir -p skills; cp -R /app/skills/paperclip skills/",
    )
    validate(destination)
    run(
        "docker",
        "run",
        "--rm",
        "--network=none",
        "--user",
        "11001:11001",
        "--volume",
        volume(destination),
        "--workdir",
        "/",
        "--env",
        "HOME=/tmp",
        "--entrypoint",
        COMMAND,
        image,
        "issue",
        "create",
        "--help",
    )


def validate(source: Path) -> None:
    for item in ("node_modules/.bin/paperclipai", "skills/paperclip/SKILL.md"):
        if not (source / item).is_file():
            raise RuntimeError(
                "The offline inputs are missing the pinned Paperclip CLI or skill."
            )


def volume(source: Path) -> str:
    return f"{source}:{TARGET}:ro"


def stage(source: Path, private: Path) -> None:
    validate(source)
    # Archive extraction uses a private umask. Workers need to traverse this mount.
    for directory, _, _ in os.walk(source):
        Path(directory).chmod(0o755)
    mount = private / NAME
    pending = mount.with_suffix(".new")
    pending.unlink(missing_ok=True)
    pending.symlink_to(source, target_is_directory=True)
    pending.replace(mount)


def mounts(private: Path) -> list[str]:
    path = private / NAME
    return [volume(path.resolve(strict=True))] if path.is_symlink() else []


def register_skill(config: dict[str, Any]) -> None:
    directories = config.setdefault("skills", {}).setdefault("external_dirs", [])
    location = TARGET + "/skills"
    if location not in directories:
        directories.append(location)
