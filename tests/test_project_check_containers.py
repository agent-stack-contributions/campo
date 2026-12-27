"""The project workflow's own scripts, run in the two images its lanes use.

Opt in with RUN_PROJECT_CHECK=1, a network and two image names:
  PROJECT_CHECK_LAN_IMAGE      built from qualification/ci/forgejo-runner.Dockerfile
  PROJECT_CHECK_OFFLINE_IMAGE  built with components/build/build.sh check TAG
Docker stands in for the Runner VM, with the Runner's own container limits. A bare
repository on a mount stands in for Forgejo, so the publish job isn't covered here.
"""

import json
import os
import subprocess
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
import yaml

from control_plane.sandbox.runner_vm import JOB_OPTIONS
from tests.test_check_project import _git

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "tests/fixtures/typescript-project"
WORKFLOW = ROOT / "examples/project/.forgejo/workflows/check.yml"
TYPESCRIPT = {
    "CHECK_COMMAND": "tsc && node --test 'src/**/*.test.ts'",
    "LOCK": "package-lock.json",
}
PYTHON = {"CHECK_COMMAND": "python check_me.py", "LOCK": "requirements.lock"}
IDNA = (
    "idna==3.10 \\\n    --hash=sha256:"
    "946d195a0d259cbba61165e88e65941f16e9b36ea6ddb97f00452bae8b1287d3\n"
)
pytestmark = pytest.mark.skipif(
    os.environ.get("RUN_PROJECT_CHECK") != "1", reason="needs Docker and a network"
)


def docker(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 -- disposable containers from named images
        ["docker", *args],  # noqa: S607
        capture_output=True,
        text=True,
        check=False,
        timeout=300,
    )


@pytest.fixture
def volume() -> Iterator[str]:
    name = f"campo-check-test-{uuid4().hex[:12]}"
    assert docker("volume", "create", name).returncode == 0
    yield name
    docker("volume", "rm", "--force", name)


def lane(
    job: str, volume: str, repositories: Path, values: dict[str, str]
) -> subprocess.CompletedProcess[str]:
    """Run one job's script the way its Runner lane does."""
    offline = job == "execute"
    image = os.environ[
        "PROJECT_CHECK_OFFLINE_IMAGE" if offline else "PROJECT_CHECK_LAN_IMAGE"
    ]
    workflow = yaml.safe_load(WORKFLOW.read_text())
    gitconfig = repositories / "gitconfig"
    if not offline:
        gitconfig.write_text("[safe]\n\tdirectory = /repositories/project.git\n")
    environment = {
        "ORIGIN": "file:///repositories",
        "REPOSITORY": "project",
        "CHECK": workflow["env"]["CHECK"],
        "CACHE": "/cache",
        "GITHUB_OUTPUT": "/dev/stdout",
        # The bare repository belongs to the test user, not to the lane's user.
        **({"GIT_CONFIG_SYSTEM": "/repositories/gitconfig"} if not offline else {}),
    } | values
    return docker(
        "run",
        "--rm",
        "--platform=linux/amd64",
        *JOB_OPTIONS.split(),
        *(["--network=none"] if offline else []),
        *(f"--env={key}={value}" for key, value in environment.items()),
        f"--volume={volume}:/cache",
        f"--volume={repositories}:/repositories:ro",
        image,
        "bash",
        "-c",
        workflow["jobs"][job]["steps"][0]["run"],
    )


def commit(tmp_path: Path, files: dict[str, str]) -> dict[str, str]:
    work, bare = tmp_path / "work", tmp_path / "repositories/project.git"
    for name, text in files.items():
        (work / name).parent.mkdir(parents=True, exist_ok=True)
        (work / name).write_text(text)
    _git(work, "init", "-q", "-b", "main")
    _git(work, "add", ".")
    identity = ("-c", "user.name=Test", "-c", "user.email=test@example.test")
    _git(work, *identity, "commit", "-qm", "initial")
    _git(tmp_path, "clone", "-q", "--bare", str(work), str(bare))
    head = (work / ".git/refs/heads/main").read_text().strip()
    return {"HEAD": head, "READ_TOKEN": "synthetic"}


def typescript_files() -> dict[str, str]:
    return {
        path.relative_to(FIXTURE).as_posix(): path.read_text()
        for path in FIXTURE.rglob("*")
        if path.is_file() and "node_modules" not in path.parts
    }


def changed_lock(change: dict[str, Any]) -> str:
    lock = json.loads((FIXTURE / "package-lock.json").read_text())
    lock["packages"]["node_modules/typescript"] |= change
    return json.dumps(lock)


def without_addresses() -> str:
    lock = json.loads((FIXTURE / "package-lock.json").read_text())
    for package in lock["packages"].values():
        package.pop("resolved", None)
    return json.dumps(lock)


@pytest.mark.parametrize(
    ("files", "exit_code"),
    [
        ({}, 0),
        ({"package-lock.json": without_addresses()}, 0),
        # A test that fails, and a type error with passing tests.
        ({"src/total.ts": "export const total = (_: number[]): number => 0;\n"}, 1),
        ({"src/wrong.ts": 'export const wrong: number = "text";\n'}, 1),
        # A well-formed hash that is not the package's.
        (
            {
                "package-lock.json": changed_lock(
                    {"integrity": "sha512-" + "A" * 86 + "=="}
                )
            },
            1,
        ),
    ],
    ids=["pass", "no-addresses", "failing-test", "type-error", "wrong-hash"],
)
def test_a_typescript_project(tmp_path, volume, files, exit_code):
    values = commit(tmp_path, typescript_files() | files) | TYPESCRIPT
    source = lane("source", volume, tmp_path / "repositories", values)
    assert source.returncode == 0, source.stderr
    execute = lane("execute", volume, tmp_path / "repositories", values)
    assert f"exit={exit_code}\n" in execute.stdout, execute.stdout + execute.stderr


@pytest.mark.parametrize(
    "lock",
    [
        changed_lock({"resolved": "git+ssh://git@example.invalid/ts.git#" + "a" * 40}),
        changed_lock({"resolved": "https://example.invalid/typescript-5.9.3.tgz"}),
        changed_lock({"integrity": None}),
        "not a lock",
    ],
    ids=["git", "url", "no-hash", "not-a-lock"],
)
def test_the_network_lane_stops_at_a_bad_typescript_lock(tmp_path, volume, lock):
    files = typescript_files() | {"package-lock.json": lock}
    values = commit(tmp_path, files) | TYPESCRIPT
    source = lane("source", volume, tmp_path / "repositories", values)
    assert source.returncode != 0
    assert "head=" not in source.stdout
    # Had the offline job run anyway, it would have found nothing to install.
    execute = lane("execute", volume, tmp_path / "repositories", values)
    assert "exit=3\n" in execute.stdout, execute.stdout + execute.stderr


@pytest.mark.parametrize(
    ("script", "exit_code"),
    [("import idna\n", 0), ("import idna\nraise SystemExit(1)\n", 1)],
)
def test_a_python_project(tmp_path, volume, script, exit_code):
    files = {"requirements.lock": IDNA, "check_me.py": script}
    values = commit(tmp_path, files) | PYTHON
    source = lane("source", volume, tmp_path / "repositories", values)
    assert source.returncode == 0, source.stderr
    execute = lane("execute", volume, tmp_path / "repositories", values)
    assert f"exit={exit_code}\n" in execute.stdout, execute.stdout + execute.stderr
