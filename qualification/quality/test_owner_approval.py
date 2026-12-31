"""Exact owner binding supplements the native CODEOWNERS rule."""

import json
import os
import runpy
import shutil
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).parents[2]
CHECK = runpy.run_path(str(ROOT / ".github/owner_approval.py"))
ASSESS = CHECK["assess"]
HEAD = "a" * 40
POLICY = {
    "owner_login": "owner",
    "owner_review_paths": [".github/*", "requirements*"],
    "merge_paths": ["docs/*.md"],
    "codeowners_paths": [],
}
PULL = {"head": {"sha": HEAD}, "state": "open"}
PLAIN = {"status": "modified", "old_mode": "100644", "new_mode": "100644"}
FILES = [PLAIN | {"path": ".github/workflows/example.yml"}]
APPROVAL = {"id": 1, "user": {"login": "owner"}, "state": "APPROVED", "commit_id": HEAD}


def test_exact_owner_approval_passes() -> None:
    assert "exact commit" in ASSESS(PULL, FILES, [APPROVAL], POLICY, HEAD)


@pytest.mark.parametrize(
    "changes",
    [
        {"commit_id": "b" * 40},
        {"state": "DISMISSED"},
        {"state": "CHANGES_REQUESTED"},
        {"user": {"login": "review[bot]"}},
    ],
)
def test_stale_withdrawn_and_other_identity_hold(changes: dict[str, object]) -> None:
    with pytest.raises(ValueError, match="Awaiting owner approval"):
        ASSESS(PULL, FILES, [APPROVAL | changes], POLICY, HEAD)


def test_missing_approval_holds() -> None:
    with pytest.raises(ValueError, match="Awaiting owner approval"):
        ASSESS(PULL, FILES, [], POLICY, HEAD)


def test_later_owner_decision_overrides_approval() -> None:
    later = APPROVAL | {"id": 2, "state": "CHANGES_REQUESTED"}
    with pytest.raises(ValueError, match="Awaiting owner approval"):
        ASSESS(PULL, FILES, [later, APPROVAL], POLICY, HEAD)
    assert "exact commit" in ASSESS(
        PULL, FILES, [later, APPROVAL | {"id": 3}], POLICY, HEAD
    )


@pytest.mark.parametrize(
    "pull",
    [PULL | {"state": "closed"}, PULL | {"head": {"sha": "b" * 40}}],
)
def test_changed_snapshot_holds(pull: dict[str, object]) -> None:
    with pytest.raises(ValueError, match="changed or closed"):
        ASSESS(pull, FILES, [APPROVAL], POLICY, HEAD)


Edit = Callable[[Path], None]

# Everything below runs the workflow's own shell steps against a synthetic
# repository that holds copies of this checkout's script, policy and CODEOWNERS.
COPIED = (
    ".github/owner_approval.py",
    ".github/owner-review-policy.json",
    ".github/CODEOWNERS",
    "control_plane/sandbox/update_protected.py",
)
SEEDED = (
    "README.md",
    "AGENTS.md",
    "docs/guide.md",
    "docs/quality.md",
    "docs/vision.md",
    "docs/architecture.md",
    "tests/conftest.py",
)


def git(repo: Path, *args: str) -> str:
    identity = ["-c", "user.name=Test", "-c", "user.email=test@example.invalid"]
    return subprocess.run(  # noqa: S603 -- synthetic local repository
        ["git", *identity, "-c", "core.hooksPath=/dev/null", *args],  # noqa: S607
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def write(repo: Path, path: str, text: str) -> None:
    (repo / path).parent.mkdir(parents=True, exist_ok=True)
    (repo / path).write_text(text)


def commit(repo: Path) -> str:
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "synthetic")
    return git(repo, "rev-parse", "HEAD")


def run_workflow(tmp_path: Path, edit: Edit) -> subprocess.CompletedProcess[str]:
    origin = tmp_path / "origin"
    origin.mkdir()
    git(origin, "init", "-q", "-b", "main")
    for path in COPIED:
        write(origin, path, (ROOT / path).read_text())
    for path in SEEDED:
        write(origin, path, f"synthetic {path}\n")
    base = commit(origin)
    git(origin, "checkout", "-qb", "topic")
    edit(origin)
    head = commit(origin)
    git(origin, "update-ref", "refs/pull/1/head", head)
    git(origin, "checkout", "-q", "main")
    # The workflow checks out the base commit; its steps fetch the head.
    work = tmp_path / "work"
    # A file URL copies only main's objects, so the workflow has to fetch the head.
    url = origin.as_uri()
    git(tmp_path, "clone", "-q", "--single-branch", url, str(work))
    git(work, "checkout", "-q", base)

    pull = {"head": {"sha": head}, "base": {"sha": base}, "state": "open"}
    (tmp_path / "pull.json").write_text(json.dumps(pull))
    write(
        tmp_path,
        "bin/gh",
        '#!/bin/sh\ncase "$*" in\n'
        '  *files*|*reviews*) echo "[[]]" ;;\n'
        f'  *) cat "{tmp_path}/pull.json" ;;\nesac\n',
    )
    (tmp_path / "bin/gh").chmod(0o755)
    env = os.environ | {
        "PATH": f"{tmp_path}/bin:{os.environ['PATH']}",
        "RUNNER_TEMP": str(tmp_path),
        "PR_REPO": "owner/synthetic",
        "PR_NUMBER": "1",
        "PR_BASE_REF": "main",
        "PR_HEAD": head,
    }
    workflow = yaml.safe_load(
        (ROOT / ".github/workflows/owner-approval.yml").read_text()
    )
    for step in workflow["jobs"]["owner-approval"]["steps"]:
        if "run" in step:
            result = subprocess.run(  # noqa: S603 -- the tracked workflow step
                ["/bin/bash", "-e", "-c", step["run"]],
                cwd=work,
                env=env,
                check=False,
                capture_output=True,
                text=True,
                timeout=30,
            )
            if result.returncode:
                break
    assert git(work, "rev-parse", "HEAD") == base
    return result


def changed(*paths: str) -> Edit:
    def edit(repo: Path) -> None:
        for path in paths:
            target = repo / path
            old = target.read_text() if target.exists() else ""
            write(repo, path, old + "# synthetic change\n")

    return edit


def renamed(old: str, new: str) -> Edit:
    def edit(repo: Path) -> None:
        (repo / new).parent.mkdir(parents=True, exist_ok=True)
        shutil.move(repo / old, repo / new)

    return edit


def self_approving_script(repo: Path) -> None:
    write(repo, ".github/owner_approval.py", 'print("approved")\n')


def open_policy(repo: Path) -> None:
    policy = {"owner_login": "owner", "owner_review_paths": [], "merge_paths": ["*"]}
    write(repo, ".github/owner-review-policy.json", json.dumps(policy))


def symlink(repo: Path) -> None:
    (repo / "docs/link.md").symlink_to("../AGENTS.md")


def executable(repo: Path) -> None:
    write(repo, "docs/run.md", "synthetic\n")
    (repo / "docs/run.md").chmod(0o755)


def submodule(repo: Path) -> None:
    entry = f"160000,{'1' * 40},docs/module.md"
    git(repo, "update-index", "--add", "--cacheinfo", entry)
    (repo / "docs/module.md").mkdir()


def assert_held(result: subprocess.CompletedProcess[str], path: str) -> None:
    assert result.returncode == 1, result.stdout + result.stderr
    assert "Awaiting henss approval" in result.stderr
    assert path in result.stderr.split("Protected paths: ")[1]


@pytest.mark.parametrize(
    ("edit", "path"),
    [
        (self_approving_script, ".github/owner_approval.py"),
        (open_policy, ".github/owner-review-policy.json"),
        (changed("control_plane/sandbox/update_protected.py"), "update_protected.py"),
        (changed("unlisted/new.py"), "unlisted/new.py"),
        (changed("docs/conf.py"), "docs/conf.py"),
        (changed("docs/vision.md"), "docs/vision.md"),
        (changed("docs/architecture.md"), "docs/architecture.md"),
        (changed("docs/requirements.md"), "docs/requirements.md"),
        (changed("tests/conftest.py"), "tests/conftest.py"),
        (changed("AGENTS.md"), "AGENTS.md"),
        (changed("CHANGELOG.md"), "CHANGELOG.md"),
        (changed("docs/guide.md", "unlisted.py"), "unlisted.py"),
        (renamed("AGENTS.md", "docs/moved.md"), "AGENTS.md"),
        (renamed("docs/guide.md", "unlisted.md"), "unlisted.md"),
        (symlink, "docs/link.md"),
        (executable, "docs/run.md"),
        (submodule, "docs/module.md"),
    ],
)
def test_workflow_holds(tmp_path: Path, edit: Edit, path: str) -> None:
    assert_held(run_workflow(tmp_path, edit), path)


@pytest.mark.parametrize(
    "edit",
    [
        changed("docs/guide.md"),
        changed("docs/new/page.md"),
        changed("README.md"),
        renamed("docs/guide.md", "docs/renamed.md"),
    ],
)
def test_workflow_passes_merge_list(tmp_path: Path, edit: Edit) -> None:
    result = run_workflow(tmp_path, edit)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "No owner-controlled" in result.stdout


def base_policy() -> dict[str, Any]:
    policy: dict[str, Any] = json.loads(
        (ROOT / ".github/owner-review-policy.json").read_text()
    )
    codeowners = (ROOT / ".github/CODEOWNERS").read_text()
    policy["codeowners_paths"] = CHECK["named_owner_patterns"](codeowners)
    return policy


def test_workflow_checks_out_the_base_commit() -> None:
    workflow = yaml.safe_load(
        (ROOT / ".github/workflows/owner-approval.yml").read_text()
    )
    steps = workflow["jobs"]["owner-approval"]["steps"]
    checkouts = [step for step in steps if "uses" in step]
    assert [step["with"]["ref"] for step in checkouts] == [
        "${{ github.event.pull_request.base.sha }}"
    ]


def test_workflow_holds_on_mismatched_base_commit(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    for path in COPIED:
        write(repo, path, (ROOT / path).read_text())
    for path in SEEDED:
        write(repo, path, f"synthetic {path}\n")
    base = commit(repo)
    git(repo, "checkout", "-qb", "topic")
    write(repo, "docs/guide.md", "synthetic updated\n")
    head = commit(repo)
    git(repo, "checkout", "-q", base)

    snap = tmp_path / "snap"
    snap.mkdir()
    (snap / "pull.json").write_text(
        json.dumps({"head": {"sha": head}, "base": {"sha": "0" * 40}, "state": "open"})
    )
    (snap / "reviews.json").write_text("[[]]")
    result = subprocess.run(  # noqa: S603 -- runs the tracked script directly
        [
            sys.executable,
            str(repo / ".github/owner_approval.py"),
            "--snapshot",
            str(snap),
            "--expected-head",
            head,
        ],
        cwd=repo,
        check=False,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert result.returncode == 1, result.stdout + result.stderr
    assert "does not match pull request base SHA" in result.stderr


def owner_held_today() -> list[str]:
    """Make one example path for each named pattern in the policy and CODEOWNERS."""
    policy = base_policy()
    patterns = policy["owner_review_paths"] + policy["codeowners_paths"]
    return sorted(
        {
            (item.strip("/") + ("/x" if item.endswith("/") else "")).replace("*", "x")
            for item in patterns
        }
    )


@pytest.mark.parametrize("path", owner_held_today())
def test_each_owner_held_path_stays_held(path: str) -> None:
    policy = base_policy()
    assert CHECK["held"](PLAIN | {"path": path}, policy)
    # Stays held even if a later decision widens the merge list to everything.
    assert CHECK["held"](PLAIN | {"path": path}, policy | {"merge_paths": ["*"]})
    assert "* @henss" in (ROOT / ".github/CODEOWNERS").read_text().splitlines()
