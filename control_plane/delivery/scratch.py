"""Remove per-pull-request scratch copies once that pull request merges.

Agents make a local copy for each pull request they work or review. Those
copies are named ``pr-<number>`` or ``pr-<number>-<suffix>`` directly under
one scratch root, and nothing else under that root is ever touched.

A copy is removed only when all of these hold:

* its name ties it to a pull request number;
* Forgejo reports that pull request as merged (``merged is True`` -- a
  closed-but-unmerged pull request does not qualify);
* it is not in use: no ``.campo-in-use`` marker, and every git checkout
  under it -- at the top level or nested below the copy -- proves that
  each local branch tip, HEAD (including a detached HEAD) and the stash
  is already published, in the merged pull request's head commit or in
  a remote ref, with no uncommitted changes.

Every doubt keeps the copy: an unknown pull-request state, a failed lookup,
a symlink, a name outside the pattern, or git that cannot prove a checkout
is clean and fully published. Deletion itself is therefore never guessed at.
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

# One JSON call to Forgejo: (path) -> parsed body.
Fetch = Callable[[str], Any]

IN_USE = ".campo-in-use"
# Only a name tying a copy to one pull request may be swept. Existing
# copies are not all named this way; widening would guess which untied
# directories are safe, risking work CAM-950 says must not be touched.
# Before changing it, re-run test_pull_number_only_accepts_pr_names.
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
    """Run one fixed git command, returning None when it cannot run at all.

    Scratch copies are untrusted input: a copy's ``.git/config`` may set
    ``core.fsmonitor`` or hooks, and the caller may have tokens and
    ``GIT_DIR``/``GIT_WORK_TREE`` set. So git runs with ``-c`` overrides
    (outranking repo config), no pager/index locks, a fresh minimal
    environment, and a 10s timeout: raising it delays merges behind a
    hung copy, lowering it keeps slow-but-provable copies. Re-run the
    real-git tests before changing the timeout.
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


def _dirty_or_stash(path: Path) -> str | None:
    """Why cleanliness or the stash is unproven, or None when both are clear."""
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
    """Why one local ref is unpublished, or None when it is published."""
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
    """Why any local ref or HEAD is unpublished, or None when all are.

    Every local ref outside ``refs/remotes`` counts -- branches, tags,
    notes, stash and any other local namespace -- not just ``refs/heads``:
    a commit reachable only from a local tag is still unpublished work.
    Annotated tags are peeled to their commit; a ref that does not
    resolve to a commit is doubt, not proof.
    """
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
    """Why linked worktrees keep this repo, or None when there are none.

    Deleting a main checkout orphans every linked worktree's admin entry
    (and vice versa), so a repo with more than one worktree is never
    swept, even when every commit is published.
    """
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
    bare = _git(path, "rev-parse", "--is-bare-repository")
    if bare is None or bare.returncode != 0:
        return "git rev-parse --is-bare-repository could not prove the checkout"
    if bare.stdout.strip() == "false":
        reason = _dirty_or_stash(path)
        if reason:
            return reason
    elif bare.stdout.strip() != "true":
        return "git did not prove whether the checkout is bare"
    # A bare repo has no worktree or stash to check; its refs are checked
    # below, same as any other checkout.
    reason = _linked_worktree_reason(path)
    if reason:
        return reason
    published, reason = _published_shas(path, head_sha)
    if reason or published is None:
        return reason
    return _check_refs(path, published)


def _is_bare_candidate(path: Path) -> bool:
    """Filesystem shape of a bare repo: HEAD, objects/ and refs/.

    A bare repo has no ``.git`` entry, so ``.git``-only detection misses
    it. This is only a candidate check; ``_check_checkout`` confirms it
    with git itself before trusting it.
    """
    try:
        return (
            (path / "HEAD").is_file()
            and (path / "objects").is_dir()
            and (path / "refs").is_dir()
        )
    except OSError:
        return False


def _find_checkouts(root: Path) -> tuple[list[Path], bool, bool]:
    """Every checkout under `root`, without following symlinks.

    Returns (checkouts, any ``.git`` entry is a symlink, traversal hit
    an error). Checkouts are directories containing a ``.git`` entry or
    bare-repo directories. ``.git`` interiors are never descended into,
    and bare repos are not descended into either. A traversal error
    fails closed: the caller must keep the copy before deleting
    anything, rather than skip a hidden checkout and delete partly.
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
        return None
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

    Dry-run unless `apply` is true. When `numbers` is given, only those pull
    requests are considered -- the rest are reported kept, not even looked up.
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

    Removal failures are surfaced explicitly: a partial ``rmtree`` leaves
    a damaged copy, and counting only "removed" would misreport that as
    nothing removed.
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
        return f"removal failed: {failed.reason}"
    removed = [outcome for outcome in outcomes if outcome.action == "removed"]
    if removed:
        return f"removed {len(removed)} scratch copy/copies"
    return "no scratch copy removed"


def main(argv: list[str] | None = None) -> int:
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
