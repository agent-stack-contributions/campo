"""Remove per-pull-request scratch copies once that pull request merges.

A ``pr-<number>`` copy is removed only when Forgejo reports it merged
and every git checkout proves all local refs, HEAD and the stash are
published. Every doubt keeps the copy.
"""

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from control_plane.clients.forgejo import ForgejoClient
from control_plane.delivery.scratch_config import (
    _config_audit,
    _is_bare_candidate,
    _loose_reason,
    _submodule_reason,
)

# One JSON call to Forgejo: (path) -> parsed body.
Fetch = Callable[[str], Any]

IN_USE = ".campo-in-use"
# Only a name tying a copy to one PR may be swept; widening would guess
# which untied directories are safe. Re-run
# test_pull_number_only_accepts_pr_names before changing it.
NAME = re.compile(r"pr-([0-9]+)(?:-[A-Za-z0-9._-]+)?\Z")


@dataclass(frozen=True)
class Outcome:
    """What happened to one entry under the scratch root."""

    path: str
    number: int | None
    action: str  # "removed", "would-remove" or "kept"
    reason: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "number": self.number,
            "action": self.action,
            "reason": self.reason,
        }


def pull_number(name: str) -> int | None:
    """The pull request a scratch name is tied to, or None for other names."""
    match = NAME.fullmatch(name)
    if match is None:
        return None
    number = int(match.group(1))
    return number if number > 0 else None


def _git(path: Path, *args: str) -> subprocess.CompletedProcess[str] | None:
    """Run one fixed git command, None when it cannot run at all.

    Run _config_audit first: -c overrides, a fresh token-free env and
    a 10s timeout do not stop copy-controlled programs. timeout=10
    bounds one local git call; on expiry it is caught as None,
    keeping the copy. Re-run real-git tests before changing it.
    """
    git = shutil.which("git")
    if git is None:
        return None
    env = {
        "PATH": os.environ.get("PATH", ""),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_SYSTEM": os.devnull,
        "GIT_TERMINAL_PROMPT": "0",
        "LC_ALL": "C",
    }
    try:
        return subprocess.run(  # noqa: S603 -- fixed git command on a local path
            [
                git,
                "--no-optional-locks",
                "--no-pager",
                "-c",
                "core.fsmonitor=false",
                "-c",
                "core.hooksPath=/dev/null",
                "-c",
                "core.pager=cat",
                "-c",
                "core.attributesFile=/dev/null",
                "-c",
                "protocol.ext.allow=never",
                "-c",
                "credential.helper=",
                "-C",
                str(path),
                *args,
            ],
            capture_output=True,
            text=True,
            env=env,
            # 10s: see docstring; on expiry the copy is kept.
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None


def _published(path: Path, sha: str, published: list[str]) -> str | None:
    """None when `sha` is, or is an ancestor of, a published commit."""
    if sha in published:
        return None
    for candidate in published:
        done = _git(path, "merge-base", "--is-ancestor", sha, candidate)
        if done is None or done.returncode not in (0, 1):
            return "git could not prove a commit is published, so it is unproven"
        if done.returncode == 0:
            return None
    return f"commit {sha} is not published in the merged head or a remote ref"


def _hidden_or_ignored(path: Path) -> str | None:
    """Why index-hidden, ignored or submodule work keeps this checkout."""
    done = _git(path, "ls-files", "-v")
    if done is None or done.returncode != 0:
        return "git ls-files could not prove tracked files are not hidden"
    for line in done.stdout.splitlines():
        if line and (line[0] == "S" or line[0].islower()):
            return "tracked file hidden by assume-unchanged or skip-worktree"
    done = _git(path, "ls-files", "--stage")
    if done is None or done.returncode != 0:
        return "git ls-files --stage could not prove there are no submodules"
    for line in done.stdout.splitlines():
        if line.split(maxsplit=1)[0] == "160000":
            return "checkout has a submodule gitlink"
    done = _git(
        path, "status", "--porcelain", "--untracked-files=all", "--ignored=matching"
    )
    if done is None or done.returncode != 0:
        return "git status --ignored could not prove there are no ignored files"
    if any(line.startswith("!!") for line in done.stdout.splitlines()):
        return "ignored file in the checkout may be the only copy"
    return None


def _dirty_or_stash(path: Path) -> str | None:
    """Why cleanliness/stash is unproven, or None when both are clear."""
    reason = _hidden_or_ignored(path)
    if reason:
        return reason
    done = _git(path, "status", "--porcelain", "--untracked-files=all")
    if done is None:
        return "git status could not run, so cleanliness is unproven"
    if done.returncode != 0:
        return "git status failed, so cleanliness is unproven"
    if done.stdout.strip():
        return "uncommitted changes in the checkout"
    done = _git(path, "stash", "list")
    if done is None:
        return "git stash list could not run, so the stash is unproven"
    if done.returncode != 0:
        return "git stash list failed, so the stash is unproven"
    if done.stdout.strip():
        return "the checkout has stash entries that are not proven published"
    return None


def _published_shas(
    path: Path, head_sha: str | None
) -> tuple[list[str] | None, str | None]:
    """Remote-ref shas plus the merged head, or a keep reason on doubt."""
    done = _git(path, "for-each-ref", "--format=%(objectname)", "refs/remotes")
    if done is None:
        return None, "git for-each-ref could not run, so remote refs are unproven"
    if done.returncode != 0:
        return None, "git for-each-ref failed, so remote refs are unproven"
    published = [line.strip() for line in done.stdout.splitlines() if line.strip()]
    if head_sha:
        published.append(head_sha)
    return published, None


def _check_one_ref(path: Path, refname: str, published: list[str]) -> str | None:
    """Why one local ref is unpublished, or None when published."""
    resolved = _git(path, "rev-parse", "--verify", "-q", f"{refname}^{{commit}}")
    if resolved is None:
        return f"git rev-parse could not run for {refname}, so it is unproven"
    if resolved.returncode != 0:
        return f"local ref {refname} does not resolve to a commit, so it is unproven"
    return _published(path, resolved.stdout.strip(), published)


def _check_head(path: Path, published: list[str]) -> str | None:
    """Why HEAD is unpublished, or None when it is (or is unborn)."""
    done = _git(path, "rev-parse", "--verify", "-q", "HEAD")
    if done is None:
        return "git rev-parse could not run, so HEAD is unproven"
    if done.returncode == 0:
        return _published(path, done.stdout.strip(), published)
    # A symbolic HEAD that does not resolve yet is an unborn branch: no
    # commit exists there. Anything else failing to resolve is doubt.
    sym = _git(path, "symbolic-ref", "-q", "HEAD")
    if sym is None or sym.returncode != 0:
        return "HEAD could not be resolved or proven published"
    return None


def _check_refs(path: Path, published: list[str]) -> str | None:
    """Why any local ref or HEAD is unpublished (all non-remote refs)."""

    done = _git(path, "for-each-ref", "--format=%(refname)")
    if done is None:
        return "git for-each-ref could not run, so local refs are unproven"
    if done.returncode != 0:
        return "git for-each-ref failed, so local refs are unproven"
    for line in done.stdout.splitlines():
        refname = line.strip()
        if refname and not refname.startswith("refs/remotes/"):
            reason = _check_one_ref(path, refname, published)
            if reason:
                return reason
    return _check_head(path, published)


def _linked_worktree_reason(path: Path) -> str | None:
    """Why linked worktrees keep this repo, or None when there are none."""
    done = _git(path, "worktree", "list", "--porcelain")
    if done is None:
        return "git worktree list could not run, so linked worktrees are unproven"
    if done.returncode != 0:
        return "git worktree list failed, so linked worktrees are unproven"
    worktrees = [
        line for line in done.stdout.splitlines() if line.startswith("worktree ")
    ]
    if len(worktrees) > 1:
        return "checkout has linked worktrees, so deleting it would break them"
    return None


def _check_checkout(path: Path, head_sha: str | None) -> str | None:
    """Why this one checkout must be kept, or None when git proves it safe."""
    reason = _config_audit(path)
    if reason:
        return reason
    reason = _submodule_reason(path)
    if reason:
        return reason
    bare = _git(path, "rev-parse", "--is-bare-repository")
    if bare is None or bare.returncode != 0:
        return "git rev-parse --is-bare-repository could not prove the checkout"
    if bare.stdout.strip() == "false":
        reason = _dirty_or_stash(path)
        if reason:
            return reason
    elif bare.stdout.strip() == "true":
        # Bare (incl. .git with core.bare=true): no worktree to prove,
        # loose files/nested checkouts may hide inside. Keep.
        return "bare repository, so its contents are unproven"
    else:
        return "git did not prove whether the checkout is bare"
    reason = _linked_worktree_reason(path)
    if reason:
        return reason
    published, reason = _published_shas(path, head_sha)
    if reason or published is None:
        return reason
    return _check_refs(path, published)


def _find_checkouts(root: Path) -> tuple[list[Path], bool, bool]:
    """Every checkout under `root`, without following symlinks.

    Returns (checkouts, any ``.git`` entry is a symlink, traversal
    error). Neither ``.git`` interiors nor bare repos are descended
    into; a traversal error fails closed, keeping the copy.
    """
    checkouts: list[Path] = []
    symlinked_git = False
    traversal_error = False
    stack = [root]
    while stack:
        current = stack.pop()
        if _is_bare_candidate(current):
            checkouts.append(current)
            continue
        try:
            entries = list(current.iterdir())
        except OSError:
            traversal_error = True
            continue
        for entry in entries:
            try:
                if entry.name == ".git":
                    if entry.is_symlink():
                        symlinked_git = True
                    checkouts.append(current)
                elif entry.is_dir() and not entry.is_symlink():
                    stack.append(entry)
            except OSError:
                traversal_error = True
    return checkouts, symlinked_git, traversal_error


def _unpublished(path: Path, head_sha: str | None) -> str | None:
    """Why any git checkout under `path` must be kept, or None when safe."""
    checkouts, symlinked_git, traversal_error = _find_checkouts(path)
    if traversal_error:
        return "could not traverse the copy to find every checkout, so it is unproven"
    if not checkouts:
        return "the copy has no git checkout to prove safe, so it is unproven"
    loose = _loose_reason(path, checkouts)
    if loose:
        return loose
    if symlinked_git:
        return "a .git entry is a symlink, so the checkout is unproven"
    if shutil.which("git") is None:
        return "git is not installed, so the checkout is unproven"
    for checkout in checkouts:
        reason = _check_checkout(checkout, head_sha)
        if reason:
            return reason
    return None


def _in_use(path: Path) -> str | None:
    """Why a copy is in use, before any pull-request lookup, or None."""
    if (path / IN_USE).exists():
        return f"marked in use by {IN_USE}"
    return None


def _merged(fetch: Fetch, slug: str, number: int) -> tuple[bool, str, str | None]:
    """Whether Forgejo reports this pull request merged, failing closed."""
    try:
        row = fetch(f"/repos/{slug}/pulls/{number}")
    except (RuntimeError, OSError, ValueError, KeyError, TypeError) as error:
        return False, f"could not verify pull request #{number}: {error}", None
    if not isinstance(row, dict):
        return False, f"unexpected reply for pull request #{number}", None
    if row.get("merged") is True:
        head = row.get("head") or {}
        sha = head.get("sha") if isinstance(head, dict) else None
        return (
            True,
            f"pull request #{number} is merged",
            sha if isinstance(sha, str) and sha else None,
        )
    state = row.get("state")
    return False, f"pull request #{number} is {state!r}, not merged", None


def _remove(path: Path, number: int, *, apply: bool) -> Outcome:
    if not apply:
        return Outcome(
            str(path), number, "would-remove", f"pull request #{number} is merged"
        )
    try:
        shutil.rmtree(path)
    except OSError as error:
        return Outcome(str(path), number, "kept", f"removal failed: {error}")
    return Outcome(str(path), number, "removed", f"pull request #{number} is merged")


def sweep(
    root: Path,
    *,
    fetch: Fetch,
    slug: str,
    numbers: Iterable[int] | None = None,
    apply: bool = False,
) -> list[Outcome]:
    """Judge every direct child of `root`; delete only merged, idle copies.

    Dry-run unless `apply`; `numbers` limits which PRs are considered.
    """
    if root.is_symlink() or not root.is_dir():
        raise ValueError(f"scratch root {root} is not a directory")
    wanted = None if numbers is None else set(numbers)
    resolved_root = root.resolve()
    outcomes: list[Outcome] = []
    for child in sorted(root.iterdir(), key=lambda entry: entry.name):
        if child.is_symlink() or not child.is_dir():
            outcomes.append(
                Outcome(
                    str(child), None, "kept", "not a plain directory under the root"
                )
            )
            continue
        if child.resolve().parent != resolved_root:
            outcomes.append(
                Outcome(str(child), None, "kept", "resolves outside the scratch root")
            )
            continue
        number = pull_number(child.name)
        if number is None:
            outcomes.append(
                Outcome(str(child), None, "kept", "name is not tied to a pull request")
            )
            continue
        if wanted is not None and number not in wanted:
            outcomes.append(
                Outcome(str(child), number, "kept", "pull request not requested")
            )
            continue
        busy = _in_use(child)
        if busy:
            outcomes.append(Outcome(str(child), number, "kept", busy))
            continue
        merged, reason, head_sha = _merged(fetch, slug, number)
        if not merged:
            outcomes.append(Outcome(str(child), number, "kept", reason))
            continue
        unpublished = _unpublished(child, head_sha)
        if unpublished:
            outcomes.append(Outcome(str(child), number, "kept", unpublished))
            continue
        outcomes.append(_remove(child, number, apply=apply))
    return outcomes


def report_sweep(fetch: Fetch, slug: str, number: int, root: Path) -> str:
    """One-line summary of an applied sweep for one pull request.

    Removal failures surface explicitly: a partial ``rmtree`` leaves a
    damaged copy that "no scratch copy removed" would misreport.
    """
    outcomes = sweep(root, fetch=fetch, slug=slug, numbers={number}, apply=True)
    failed = next(
        (
            outcome
            for outcome in outcomes
            if outcome.action == "kept" and outcome.reason.startswith("removal failed")
        ),
        None,
    )
    if failed:
        # "failed:" prefix: merge.main exits non-zero only on values
        # starting with "failed", so "removal failed" alone would pass.
        return f"failed: {failed.reason}"
    removed = [outcome for outcome in outcomes if outcome.action == "removed"]
    if removed:
        return f"removed {len(removed)} scratch copy/copies"
    return "no scratch copy removed"


def main(argv: list[str] | None = None) -> int:
    # --root: only direct pr-<number> children; wrong root sweeps the
    # wrong copies. --repository/--git-url: merged proof comes only
    # from this Forgejo. --token-env: token by name, never on the
    # command line; missing var fails closed (return 2).
    # --number: repeatable allowlist. --apply: without it, dry run.
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", required=True, help="scratch root to sweep")
    parser.add_argument("--repository", required=True, help="owner/repo")
    parser.add_argument("--git-url", required=True, help="Forgejo API origin")
    parser.add_argument(
        "--token-env",
        default="CAMPO_FORGEJO_TOKEN",
        help="environment variable holding the Forgejo token",
    )
    parser.add_argument(
        "--number",
        type=int,
        action="append",
        default=None,
        help="only consider this pull request (repeatable); default: all",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="remove eligible copies (default: dry-run, report only)",
    )
    args = parser.parse_args(argv)
    try:
        forge = ForgejoClient(args.git_url, os.environ[args.token_env])
        outcomes = sweep(
            Path(args.root),
            fetch=forge.call,
            slug=args.repository,
            numbers=args.number,
            apply=args.apply,
        )
    except (OSError, RuntimeError, ValueError, KeyError) as error:
        print(f"scratch sweep failed: {error}", file=sys.stderr)
        return 2
    json.dump([outcome.as_dict() for outcome in outcomes], sys.stdout, indent=2)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
