"""Remove per-pull-request scratch copies once that pull request merges.
A ``pr-<number>`` copy needs a merged PR and every checkout proving
refs, HEAD and stash published; every doubt keeps the copy.
"""

import argparse
import json
import os
import re
import shutil
import sys
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from control_plane.clients.forgejo import ForgejoClient
from control_plane.delivery.scratch_config import (
    _alternates_borrower_reason,
    _config_audit,
    _git,
    _git_lines,
    _gitdir_and_common,
    _is_bare_candidate,
    _loose_reason,
    _parse_published_shas,
    _parse_ref_records,
    _submodule_reason,
)

# One JSON call to Forgejo: (path) -> parsed body.
Fetch = Callable[[str], Any]

IN_USE = ".campo-in-use"
# Only a name tying a copy to one PR may be swept; widening would guess.
# Re-run test_pull_number_only_accepts_pr_names before changing it.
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


def _gitlink_reason(path: Path) -> str | None:
    """Why a submodule gitlink keeps this checkout, or None when clear."""
    done = _git(path, "ls-files", "--stage")
    if done is None or done.returncode != 0:
        return "git ls-files --stage could not prove there are no submodules"
    for line in _git_lines(done.stdout):
        mode, separator, _rest = line.partition(" ")
        if not separator:
            return (
                "git ls-files --stage returned an unparseable line, so it is unproven"
            )
        if mode == "160000":
            return "checkout has a submodule gitlink"
    return None


def _hidden_or_ignored(path: Path) -> str | None:
    """Why index-hidden, ignored or submodule work keeps this checkout."""
    done = _git(path, "ls-files", "-v")
    if done is None or done.returncode != 0:
        return "git ls-files could not prove tracked files are not hidden"
    for line in _git_lines(done.stdout):
        if not line:
            return "git ls-files returned an unparseable line, so it is unproven"
        if line[0] == "S" or line[0].islower():
            return "tracked file hidden by assume-unchanged or skip-worktree"
    reason = _gitlink_reason(path)
    if reason:
        return reason
    done = _git(
        path, "status", "--porcelain", "--untracked-files=all", "--ignored=matching"
    )
    if done is None or done.returncode != 0:
        return "git status --ignored could not prove there are no ignored files"
    if any(line.startswith("!!") for line in _git_lines(done.stdout)):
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
    if done.stdout:
        return "uncommitted changes in the checkout"
    done = _git(path, "stash", "list")
    if done is None:
        return "git stash list could not run, so the stash is unproven"
    if done.returncode != 0:
        return "git stash list failed, so the stash is unproven"
    if done.stdout:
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
    parsed = _parse_published_shas(done.stdout)
    if isinstance(parsed, str):
        return None, parsed
    if head_sha:
        parsed.append(head_sha)
    return parsed, None


def _check_one_ref(
    path: Path, refname: str, objecttype: str, published: list[str]
) -> str | None:
    """Why one local ref is unpublished, or None when published."""
    if objecttype != "commit":
        # Non-commit objects (annotated tags) hold unpublished data
        # even when the peeled commit is published.
        return f"{refname} is a {objecttype}, not a commit, so it is unproven"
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
    # Unborn symbolic HEAD has no commit; other failures are doubt.
    sym = _git(path, "symbolic-ref", "-q", "HEAD")
    if sym is None or sym.returncode != 0:
        return "HEAD could not be resolved or proven published"
    return None


def _check_refs(path: Path, published: list[str]) -> str | None:
    """Why any local ref or HEAD is unpublished (all non-remote refs)."""
    done = _git(path, "for-each-ref", "--format=%(refname)%00%(objecttype)")
    if done is None or done.returncode != 0:
        return "git for-each-ref could not prove local refs, so they are unproven"
    parsed = _parse_ref_records(done.stdout)
    if isinstance(parsed, str):
        return parsed
    for refname, objecttype in parsed:
        if refname.startswith("refs/remotes/"):
            continue
        reason = _check_one_ref(path, refname, objecttype, published)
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
        line for line in _git_lines(done.stdout) if line.startswith("worktree ")
    ]
    if len(worktrees) > 1:
        return "checkout has linked worktrees, so deleting it would break them"
    return None


def _state_file_reason(path: Path) -> str | None:
    """Why grafts or an in-progress operation keeps this checkout, or None.
    Grafts rewrite parentage; markers hold work status/stash miss (e.g. autostash).
    """
    if (located := _gitdir_and_common(path)) is None:
        return "could not locate the checkout's git directory, so it is unproven"
    gitdir, common = located
    markers = (
        "rebase-merge",
        "rebase-apply",
        "sequencer",
        "MERGE_HEAD",
        "MERGE_AUTOSTASH",
        "CHERRY_PICK_HEAD",
        "REVERT_HEAD",
    )
    for base in (gitdir, common):
        try:
            if (base / "info" / "grafts").exists():
                return "checkout has an info/grafts file, so ancestry is unproven"
            for marker in markers:
                entry = base / marker
                if entry.is_symlink() or entry.exists():
                    return f"checkout has in-progress operation state {marker}"
        except OSError:
            return "could not inspect the checkout's git directory, so it is unproven"
    return None


def _bare_or_dirty(path: Path) -> str | None:
    """Why bare-ness or cleanliness keeps this checkout, or None."""
    bare = _git(path, "rev-parse", "--is-bare-repository")
    if bare is None or bare.returncode != 0:
        return "git rev-parse --is-bare-repository could not prove the checkout"
    if bare.stdout.strip() == "false":
        return _dirty_or_stash(path)
    if bare.stdout.strip() == "true":
        # Bare (incl. core.bare=true): loose/nested work may hide inside.
        return "bare repository, so its contents are unproven"
    return "git did not prove whether the checkout is bare"


def _check_checkout(path: Path, head_sha: str | None) -> str | None:
    """Why this one checkout must be kept, or None when git proves it safe."""
    reason = (
        _config_audit(path)
        or _submodule_reason(path)
        or _state_file_reason(path)
        or _bare_or_dirty(path)
        or _linked_worktree_reason(path)
    )
    if reason:
        return reason
    published, reason = _published_shas(path, head_sha)
    if reason or published is None:
        return reason
    return _check_refs(path, published)


def _find_checkouts(root: Path) -> tuple[list[Path], bool, bool]:
    """Every checkout under `root`, without following symlinks.
    Returns (checkouts, symlinked ``.git``, traversal error); no descent
    into ``.git`` interiors or bare repos; traversal errors fail closed.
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
    return f"marked in use by {IN_USE}" if (path / IN_USE).exists() else None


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


def _keep_reason(root: Path, child: Path, head_sha: str | None) -> str | None:
    """Why an otherwise merged copy must be kept, or None when safe."""
    return _unpublished(child, head_sha) or _alternates_borrower_reason(root, child)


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
    # Resolve once: a relative root makes config-audit --file paths
    # relative to its neutral cwd and fails safe on every copy.
    root = root.resolve()
    wanted = None if numbers is None else set(numbers)
    outcomes: list[Outcome] = []
    for child in sorted(root.iterdir(), key=lambda entry: entry.name):
        if child.is_symlink() or not child.is_dir():
            outcomes.append(
                Outcome(
                    str(child), None, "kept", "not a plain directory under the root"
                )
            )
            continue
        if child.resolve().parent != root:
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
        unpublished = _keep_reason(root, child, head_sha)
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
    # --root: direct pr-<number> children only; --repository/--git-url
    # proof only from this Forgejo; --token-env by name only, missing
    # fails closed. --number: allowlist; --apply else dry run.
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
        help="only consider this PR (repeatable); default: all",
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
