"""Install and check a worker-owned Codex CLI without passing it any secrets."""

import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

PACKAGE = "@openai/codex"
ROOT = "campo-codex"


def config(spec: dict[str, Any]) -> str:
    return (
        'model_provider = "campo_gateway"\n'
        f"model = {json.dumps(spec['models'][0])}\n"
        "\n[model_providers.campo_gateway]\n"
        'name = "Campo gateway"\n'
        f"base_url = {json.dumps(spec['url'])}\n"
        f"env_key = {json.dumps(spec['key_var'])}\n"
        'wire_api = "responses"\n'
    )


def launcher() -> str:
    return (
        "#!/bin/sh\n"
        "set -eu\n"
        'root=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)\n'
        'export CODEX_HOME="$root/config"\n'
        'exec "$root/node_modules/.bin/codex" "$@"\n'
    )


def lock_matches(path: Path, version: str) -> bool:
    try:
        lock = json.loads(path.read_text())["packages"]
        codex = lock["node_modules/" + PACKAGE]
        return (
            lock[""]["dependencies"] == {PACKAGE: version}
            and codex["version"] == version
            and all(
                row.get("integrity", "").startswith("sha512-")
                for name, row in lock.items()
                if name
            )
        )
    except (OSError, KeyError, TypeError, ValueError, AttributeError):
        return False


def checked_version(path: Path, spec: dict[str, Any]) -> bool:
    pin = spec["package"].removeprefix("npm:@openai/codex@")
    if not lock_matches(path / "package-lock.json", pin):
        return False
    try:
        manifest = path / "node_modules" / PACKAGE / "package.json"
        if json.loads(manifest.read_text())["version"] != pin:
            return False
        result = subprocess.run(  # noqa: S603 -- worker-owned CLI as that same UID
            [str(path / "node_modules/.bin/codex"), "--version"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        return result.returncode == 0 and result.stdout.strip() == f"codex-cli {pin}"
    except (OSError, KeyError, TypeError, ValueError, subprocess.SubprocessError):
        return False


def configured(path: Path, spec: dict[str, Any]) -> bool:
    try:
        return (
            (path / "config/config.toml").read_text() == config(spec)
            and (path / "codex").read_text() == launcher()
            and os.access(path / "codex", os.X_OK)
        )
    except (OSError, ValueError):
        return False


def remove(path: Path) -> None:
    if path.is_symlink() or not path.is_dir():
        path.unlink(missing_ok=True)
    else:
        shutil.rmtree(path)


def npm(path: Path, *args: str) -> None:
    env = {
        k: v for k, v in os.environ.items() if not k.lower().startswith("npm_config_")
    }
    for key in ("registry", "cafile", "min_release_age"):
        name = f"npm_config_{key}"
        if name in os.environ:
            env[name] = os.environ[name]
    executable = shutil.which("npm")
    if executable is None:
        raise RuntimeError("The worker image has no npm client.")
    result = subprocess.run(  # noqa: S603 -- native package client as the worker UID
        [
            executable,
            *args,
            "--ignore-scripts",
            "--no-audit",
            "--no-fund",
            "--omit-lockfile-registry-resolved",
            "--userconfig=/dev/null",
            f"--globalconfig={path / '.npm-global'}",
        ],
        cwd=path,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        # Two npm calls (lock + ci) fit inside tool_delivery.apply_cli's 240s budget.
        timeout=110,
    )
    if result.returncode:
        if "ETARGET" in result.stderr:
            raise RuntimeError(
                "The Codex pin is missing or too new for the package policy."
            )
        raise RuntimeError(
            "npm could not install Codex. Check the registry and package policy."
        )


def install(path: Path, spec: dict[str, Any]) -> None:
    if not path.is_symlink() and checked_version(path, spec) and configured(path, spec):
        return
    pin = spec["package"].removeprefix("npm:@openai/codex@")
    with tempfile.TemporaryDirectory(dir=path.parent, prefix=".install-") as temp:
        staged = Path(temp) / "tool"
        staged.mkdir(mode=0o700)
        (staged / "package.json").write_text(
            json.dumps(
                {
                    "private": True,
                    "dependencies": {PACKAGE: pin},
                }
            )
        )
        lock = path / "package-lock.json"
        if not path.is_symlink() and lock_matches(lock, pin):
            shutil.copyfile(lock, staged / lock.name)
        else:
            npm(staged, "install", "--package-lock-only")
        if not lock_matches(staged / lock.name, pin):
            raise RuntimeError(
                "npm did not produce an integrity lock for the Codex pin."
            )
        npm(staged, "ci")
        if not checked_version(staged, spec):
            raise RuntimeError("The installed Codex CLI does not match the pin.")
        (staged / "config").mkdir(mode=0o700)
        (staged / "config/config.toml").write_text(config(spec))
        (staged / "codex").write_text(launcher())
        (staged / "codex").chmod(0o700)
        remove(path)
        staged.rename(path)


def apply(profile: Path, specs: dict[str, Any]) -> None:
    if os.getuid() == 0 or not profile.is_dir():
        raise RuntimeError(
            "Codex setup requires an existing unprivileged worker profile."
        )
    root = profile / ROOT
    if not specs:
        remove(root)
        return
    if root.is_symlink():
        root.unlink()
    root.mkdir(mode=0o700, exist_ok=True)
    for path in root.iterdir():
        if path.name not in specs:
            remove(path)
    for name, spec in specs.items():
        install(root / name, spec)


if __name__ == "__main__" and len(sys.argv) == 3 and sys.argv[2] == "apply":
    try:
        apply(Path(sys.argv[1]), json.load(sys.stdin))
    except RuntimeError as error:
        sys.exit(str(error))
    except (OSError, ValueError, subprocess.SubprocessError):
        sys.exit("Could not set up Codex in the worker profile.")
