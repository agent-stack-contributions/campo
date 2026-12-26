"""Remove per-pull-request scratch copies once that pull request merges.

Agents make a local copy for each pull request they work or review. Those
copies are named ``pr-<number>`` or ``pr-<number>-<suffix>`` directly under
one scratch root, and nothing else under that root is ever touched.

A copy is removed only when all of these hold:

* its name ties it to a pull request number;
* Forgejo reports that pull request as merged (``merged is True`` -- a
  closed-but-unmerged pull request does not qualify);
* it is not in use: no ``.campo-in-use`` marker, and, when it is a git
  checkout, no uncommitted changes.

Every doubt keeps the copy: an unknown pull-request state, a failed lookup,
a symlink, a name outside the pattern, or git that cannot prove the checkout
is clean. Deletion itself is therefore never guessed at.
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


def _in_use(path: Path) -> str | None:
    """Why a copy is in use, or None when nothing says it is."""
    if (path / IN_USE).exists():
        return f"marked in use by {IN_USE}"
    git = shutil.which("git")
    if (path / ".git").exists():
        if git is None:
            return "git is not installed, so cleanliness is unproven"
        try:
            done = subprocess.run(  # noqa: S603 -- fixed git command on a local path
                [git, "-C", str(path), "status", "--porcelain"],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            return "git status could not run, so cleanliness is unproven"
        if done.returncode != 0:
            return "git status failed, so cleanliness is unproven"
        if done.stdout.strip():
            return "uncommitted changes in the checkout"
    return None


def _merged(fetch: Fetch, slug: str, number: int) -> tuple[bool, str]:
    """Whether Forgejo reports this pull request merged, failing closed."""
    try:
        row = fetch(f"/repos/{slug}/pulls/{number}")
    except (RuntimeError, OSError, ValueError, KeyError, TypeError) as error:
        return False, f"could not verify pull request #{number}: {error}"
    if not isinstance(row, dict):
        return False, f"unexpected reply for pull request #{number}"
    if row.get("merged") is True:
        return True, f"pull request #{number} is merged"
    state = row.get("state")
    return False, f"pull request #{number} is {state!r}, not merged"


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
        merged, reason = _merged(fetch, slug, number)
        if not merged:
            outcomes.append(Outcome(str(child), number, "kept", reason))
            continue
        outcomes.append(_remove(child, number, apply=apply))
    return outcomes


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
