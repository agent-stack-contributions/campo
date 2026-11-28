"""Exercise this checkout's native commands in disposable source copies."""

import os
import shutil
import subprocess
import tomllib
from dataclasses import dataclass
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


@dataclass
class Workspace:
    """A synthetic copy; commands and policies come from the repository under test."""

    root: Path
    environment: dict[str, str]
    request: pytest.FixtureRequest

    def run(self, command: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(  # noqa: S603 -- native configured check, synthetic inputs
            ["/bin/sh", "-ec", command],
            cwd=self.root,
            env=self.environment,
            capture_output=True,
            text=True,
            timeout=90,
            check=False,
        )

    def configured(self, task: str, prefix: str) -> str:
        config = tomllib.loads((self.root / "mise.toml").read_text())
        matches = [s for s in config["tasks"][task]["run"] if s.startswith(prefix)]
        assert len(matches) == 1, (task, prefix, matches)
        return str(matches[0])

    def record(self, label: str, result: subprocess.CompletedProcess[str]) -> None:
        self.request.node.user_properties.extend(
            [
                (label + "_exit", result.returncode),
                (label + "_output", result.stdout + result.stderr),
            ]
        )

    def pair(self, case: "GateCase") -> None:
        path = self.root / case.path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(case.bad)
        command = self.configured(case.task, case.prefix)
        red = self.run(command)
        self.record("red", red)
        assert red.returncode != 0, red.stdout + red.stderr
        assert case.diagnostic in red.stdout + red.stderr
        path.write_text(case.good)
        green = self.run(command)
        self.record("green", green)
        assert green.returncode == 0, green.stdout + green.stderr


@dataclass(frozen=True)
class GateCase:
    """One violation and its correction, without changing the admitted rules."""

    path: str
    bad: str
    good: str
    task: str
    prefix: str
    diagnostic: str


def copy_workspace(target: Path, request: pytest.FixtureRequest) -> Workspace:
    copy_tracked_files(ROOT, target)
    env = os.environ.copy()
    # Resolve installed tools from this checkout; never copy account/config files.
    env["PYTHONPATH"] = str(target / "src")
    env["MISE_TRUSTED_CONFIG_PATHS"] = str(target)
    env["ANSIBLE_COLLECTIONS_PATH"] = str(ROOT / ".ansible/collections")
    # Native pre-commit entries call mise, whose venv must resolve the same tools.
    (target / ".venv").symlink_to(ROOT / ".venv", target_is_directory=True)
    (target / "node_modules").symlink_to(
        ROOT / "node_modules", target_is_directory=True
    )
    workspace = Workspace(target, env, request)
    result = workspace.run("git init --quiet")
    assert result.returncode == 0, result.stderr
    return workspace


def copy_tracked_files(source: Path, target: Path) -> None:
    """Use Git's source inventory; never copy ignored local credentials or state."""
    result = subprocess.run(
        ["git", "ls-files", "--cached", "-z"],  # noqa: S607 -- pinned CI Git
        cwd=source,
        capture_output=True,
        check=True,
        timeout=15,
    )
    for name in result.stdout.split(b"\0"):
        if not name:
            continue
        relative = Path(os.fsdecode(name))
        original = source / relative
        assert not original.is_symlink(), (
            "Synthetic copies require regular tracked files"
        )
        destination = target / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(original, destination)
