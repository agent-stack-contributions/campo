"""Run only on a disposable Linux Docker host with mount privileges.

python -m qualification.probes.readonly_mounts
Uses the actual host renderer but starts only a local, isolated BusyBox service.
"""

from __future__ import annotations

import json
import os
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path
from types import FrameType
from typing import Any

import yaml

from control_plane.host import cli

# Defer termination until the current command finishes so cleanup can account
# for a successful mount or container creation.
_terminated = False


def terminate(_signum: int, _frame: FrameType | None) -> None:
    global _terminated
    _terminated = True


def check_signal() -> None:
    if _terminated:
        raise SystemExit(128 + signal.SIGTERM)


def run(
    *args: str, check: bool = True, cleanup: bool = False
) -> subprocess.CompletedProcess[str]:
    if not cleanup:
        check_signal()
    return subprocess.run(args, text=True, capture_output=True, check=check)  # noqa: S603 -- fixed commands in disposable deployment


def require(condition: bool, label: str) -> None:
    if not condition:
        raise RuntimeError(label)
    print(f"PASS: {label}", flush=True)


def render(root: Path, source: Path | None) -> None:
    profile: dict[str, Any] = {
        "id": "reader",
        "port": 8642,
        "model": {"provider": "openai-codex", "name": "gpt-5.4"},
    }
    if source:
        profile["readonly_mounts"] = [{"source": str(source), "target": "/mnt/data"}]
    path = root / "host.yaml"
    path.write_text(
        yaml.safe_dump(
            {
                "name": "mount-check",
                "state_dir": str(root / "state"),
                "paperclip": {"port": 3100, "public_url": "http://127.0.0.1:3100"},
                "hermes": {"runtime": "container", "profiles": [profile]},
            }
        )
    )
    cli.main(["apply", str(path), "--render-only"])
    services = yaml.safe_load((root / "state/hermes/compose.yaml").read_text())[
        "services"
    ]
    volumes = [
        v
        for v in services["hermes-reader"]["volumes"]
        if isinstance(v, dict) and v["target"] == "/mnt/data"
    ]
    service = {
        "image": "busybox:1.36",
        "network_mode": "none",
        "command": ["sleep", "600"],
        "volumes": volumes,
    }
    (root / "probe.yaml").write_text(yaml.safe_dump({"services": {"reader": service}}))


def check_access(compose: list[str], folder: str) -> None:
    base = [*compose, "exec", "-T", "reader"]
    file = f"{folder}/sample"
    require(run(*base, "cat", file).stdout == "sample", f"read {file}")
    operations = [
        ["touch", f"{folder}/new"],
        ["sh", "-c", f"echo change > {file}"],
        ["chmod", "600", file],
        ["rm", file],
    ]
    for op in operations:
        result = run(*base, *op, check=False)
        require(
            result.returncode != 0 and "read-only file system" in result.stderr.lower(),
            f"read-only: {op}",
        )


def check_bind(compose: list[str], source: Path) -> None:
    container = run(*compose, "ps", "-q", "reader").stdout.strip()
    info = json.loads(run("docker", "inspect", container).stdout)[0]
    require(
        any(
            m["Destination"] == "/mnt/data" and m["Source"] == str(source)
            for m in info["Mounts"]
        ),
        "running container has the exact source",
    )
    require(
        any(
            m.get("Target") == "/mnt/data"
            and m.get("BindOptions", {}).get("ReadOnlyForceRecursive") is True
            and m["BindOptions"].get("Propagation") == "rprivate"
            for m in info["HostConfig"].get("Mounts") or []
        ),
        "Engine requires recursive read-only and rprivate",
    )


def exercise(root: Path, compose: list[str]) -> None:
    source = root / "$work: folder"
    child = source / "later"
    child.mkdir(parents=True)
    (source / "sample").write_text("sample")
    render(root, source)
    model = json.loads(run(*compose, "config", "--format", "json").stdout)
    volume = model["services"]["reader"]["volumes"][0]
    require(
        volume["bind"]["recursive"] == "readonly",
        "parsed Compose recursive mode",
    )
    up = [*compose, "up", "-d", "--wait", "--pull", "never"]
    run(*up)
    check_bind(compose, source)
    check_access(compose, "/mnt/data")
    run(*compose, "down")
    late = root / "late"
    late.mkdir()
    (late / "sample").write_text("sample")
    run("mount", "--bind", str(late), str(child))
    try:
        run(*up)
        check_bind(compose, source)
        check_access(compose, "/mnt/data/later")
    finally:
        unmount(child)
    run(*compose, "down")
    moved = root / "moved"
    source.rename(moved)
    result = run(*up, check=False)
    require(
        result.returncode != 0 and not source.exists() and str(source) in result.stderr,
        "missing source refused and not created",
    )
    moved.rename(source)
    run(*up)
    old = run(*compose, "ps", "-q", "reader").stdout.strip()
    render(root, None)
    run(*up)
    new = run(*compose, "ps", "-q", "reader").stdout.strip()
    require(
        bool(new and old and new != old)
        and all(
            m["Destination"] != "/mnt/data"
            for m in json.loads(run("docker", "inspect", new).stdout)[0]["Mounts"]
        ),
        "re-render plus Compose up recreated service without mount",
    )


class UnmountError(RuntimeError):
    """Never recursively delete a tree that may still be mounted."""


def unmount(child: Path) -> None:
    try:
        run("umount", str(child), cleanup=True)
    except (OSError, subprocess.CalledProcessError) as exc:
        print(f"Manual cleanup: sudo umount {shlex.quote(str(child))}", file=sys.stderr)
        raise UnmountError(str(exc)) from exc


def main() -> None:
    signal.signal(signal.SIGTERM, terminate)
    project = f"mountcheck-{uuid.uuid4().hex}"
    root = Path(tempfile.mkdtemp()).resolve()
    print(f"Project: {project} Folder: {root}", flush=True)
    os.environ["XDG_CONFIG_HOME"] = str(root / "xdg")
    compose = ["docker", "compose", "-p", project, "-f", str(root / "probe.yaml")]
    safe_to_remove = True
    try:
        run("docker", "version", "--format", "{{.Server.Version}}")
        print(
            run(
                "docker",
                "info",
                "--format",
                "Engine {{.ServerVersion}} Kernel {{.KernelVersion}}",
            ).stdout.strip()
        )
        print(run("docker", "compose", "version").stdout.strip())
        exercise(root, compose)
    except UnmountError:
        safe_to_remove = False
        raise
    finally:
        if (root / "probe.yaml").exists():
            run(*compose, "down", "-v", cleanup=True)
        if safe_to_remove:
            shutil.rmtree(root)
    check_signal()
    print("all checks passed")


if __name__ == "__main__":
    try:
        main()
    except subprocess.CalledProcessError as error:
        raise SystemExit(error.stderr or str(error)) from error
