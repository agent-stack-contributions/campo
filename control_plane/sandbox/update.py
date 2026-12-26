"""Show the sandbox's merged work, refuse unsafe updates and apply a confirmed commit.

`show` stores the fetched commit as Git data and changes nothing else. `run` changes the
sandbox only after the owner types that commit's ID. Commit subjects, paths and the check
result come from inside the sandbox, so they are shown as evidence and never trusted.
"""

import re
import subprocess
import tarfile
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any

from control_plane.sandbox import lifecycle
from control_plane.sandbox.handoff import git, oid
from control_plane.sandbox.release import ROOT
from control_plane.sandbox.update_check import require_passing_check
from control_plane.sandbox.update_fetch import fetch_main
from control_plane.sandbox.update_protected import (
    ChangedPath,
    is_protected,
    sort_changed_paths,
)

if TYPE_CHECKING:
    from control_plane.sandbox.instance import Sandbox

# Paperclip's default folder for its own database dumps, inside the server container.
# Re-test after a Paperclip update: `campo sandbox update` must still print an age on a
# sandbox that has run for more than 12 hours.
FIND_BACKUPS = (
    "find /paperclip/instances -path '*/data/backups/*' -type f "
    "-name '*.sql*' -size +0 -printf '%T@\\n'"
)
SERVER_FILTERS = (
    "--filter",
    "label=com.docker.compose.project=campo-sandbox-paperclip",
    "--filter",
    "label=com.docker.compose.service=server",
)

# What a missing or malformed file, check result or sandbox reply raises. Each one becomes
# a refusal, so that it can't hide the other reasons or the backup age.
UNREADABLE = (
    RuntimeError,
    OSError,
    ValueError,
    LookupError,
    TypeError,
    AttributeError,
    subprocess.SubprocessError,
)


def printable(text: str) -> str:
    """Escape control characters, so sandbox text can't rewrite the terminal output."""
    return "".join(char if char.isprintable() else ascii(char)[1:-1] for char in text)


def reason(error: Exception) -> str:
    """Campo's own errors are sentences. Others, such as a KeyError, need their type."""
    text = printable(str(error))
    if type(error) in (RuntimeError, ValueError):
        return text
    return f"{type(error).__name__}: {text}"


def tree_changes(checkout: Path, old: str, new: str) -> list[ChangedPath]:
    """Every path that differs between two commits, protected paths first.

    Git's raw tree comparison ignores `.gitattributes`, so `export-ignore` can't hide a
    file. Without rename detection, both sides of a move are judged as separate paths.
    """
    fields = git(
        checkout,
        "--no-replace-objects",
        "diff-tree",
        "-r",
        "-z",
        "--raw",
        "--no-renames",
        "--ignore-submodules=none",
        oid(old),
        oid(new),
        raw=True,
    ).split("\0")[:-1]
    changes = []
    for header, path in zip(fields[::2], fields[1::2], strict=True):
        old_mode, new_mode, _, _, status = header.removeprefix(":").split()
        changes.append(
            {
                "path": path,
                "status": status,
                "old_mode": old_mode,
                "new_mode": new_mode,
            }
        )
    return sort_changed_paths(changes)


def local_changes(checkout: Path) -> list[str]:
    """Uncommitted and untracked files, without refreshing the checkout's index."""
    return [
        line
        for line in git(
            checkout,
            "--no-optional-locks",
            "status",
            "--porcelain",
            "-z",
            "--no-renames",
            "--untracked-files=all",
            "--ignore-submodules=none",
            raw=True,
        ).split("\0")
        if line
    ]


def show_commits(checkout: Path, applied: str, commit: str) -> None:
    lines = git(
        checkout,
        "--no-replace-objects",
        "log",
        "-z",
        "--no-show-signature",
        "--format=%h %s",
        f"{applied}..{commit}",
        raw=True,
    ).split("\0")
    commits = [line for line in lines if line]
    print(f"\nCommits ({len(commits)}):")
    for line in commits:
        print(f"  {printable(line)}")


def show_files(changes: list[ChangedPath], unread: set[str]) -> None:
    print(f"\nChanged files ({len(changes)}), protected first:")
    for change in changes:
        label = "inside-only"
        if is_protected(change):
            label = "protected"
        if change.path in unread:
            label = "protected, differs from the host checkout"
        print(f"  {change.status:<10} {printable(change.path)} [{label}]")


def backup_age(lab: "Sandbox") -> str:
    """The age of Paperclip's newest database dump. It is information, not a gate."""
    try:
        servers = (
            lab.guest(
                "docker", "ps", "--quiet", *SERVER_FILTERS, capture=True, data=b""
            )
            .decode()
            .split()
        )
        if len(servers) != 1:
            return "unknown, because Paperclip isn't running"
        found = lab.guest(
            "docker",
            "exec",
            servers[0],
            "sh",
            "-c",
            FIND_BACKUPS,
            capture=True,
            data=b"",
        )
        times = [
            float(line)
            for line in found.decode().splitlines()
            if re.fullmatch(r"\d+(\.\d+)?", line)
        ]
    except (OSError, ValueError, subprocess.SubprocessError):
        return "unknown, because the backup folder could not be read"
    if not times:
        return "none found under /paperclip/instances"
    # The VM's clock can run slightly ahead of the host's.
    minutes = max(0, int(time.time() - max(times))) // 60
    return f"{minutes // 60} h {minutes % 60} min old"


def show(
    lab: "Sandbox", alias: str, file: Path, checkout: Path = ROOT
) -> tuple[str, dict[str, Any] | None] | None:
    """Print one update and return its commit and settings, or None if nothing is new.

    Raise after printing everything if the update must be refused.
    """
    applied = oid(lab.read()["revision"])
    commit = fetch_main(lab, alias, checkout)
    if commit == applied:
        print(f"{lab.name} already runs {alias} main at {commit}.")
        return None
    host = oid(git(checkout, "rev-parse", "--verify", "HEAD"))
    refusals = []
    shown = None

    print(f"Update {lab.name} to {alias} main\n  from {applied}\n  to   {commit}")
    show_commits(checkout, applied, commit)

    # The owner reads protected changes and moves the host checkout to them. A protected
    # file is accepted only when the checkout holds the same version. Comparing with the
    # applied revision instead would have refused 58 of 60 measured merges.
    unread = {
        change.path
        for change in tree_changes(checkout, host, commit)
        if is_protected(change)
    }
    show_files(tree_changes(checkout, applied, commit), unread)
    if unread:
        refusals.append(
            f"Protected files differ from the host checkout at {host}. Read them "
            f"with `git diff --text HEAD {commit}`, then update the checkout to that "
            "commit: " + ", ".join(printable(path) for path in sorted(unread))
        )
    if dirty := local_changes(checkout):
        refusals.append(
            "The host checkout has uncommitted changes. Commit or remove them: "
            + ", ".join(printable(line[3:]) for line in dirty)
        )

    try:
        require_passing_check(lab, alias, commit)
        print("\nCheck result: success")
    except UNREADABLE as error:
        print("\nCheck result: not passed")
        refusals.append(f"No passing campo/check result: {reason(error)}")

    print("\nSettings:")
    try:
        shown = lifecycle.review(lab, file, revision=commit)
    except UNREADABLE as error:
        print("could not be compared")
        refusals.append(
            f"The settings in {file} could not be compared: {reason(error)}"
        )
    print(f"\nNewest Paperclip database backup: {backup_age(lab)}")

    if refusals:
        reasons = "\n".join(f"- {refusal}" for refusal in refusals)
        raise RuntimeError(f"Update refused. Nothing was changed.\n{reasons}")
    print(f"\nNo reason to refuse {commit}.")
    return commit, shown


def confirmed(commit: str) -> bool:
    """Only the whole ID counts, so that a yes by habit applies nothing."""
    try:
        return input("\nType the commit ID to apply it: ").strip() == commit
    except EOFError:
        return False


def run(lab: "Sandbox", alias: str, file: Path, checkout: Path = ROOT) -> None:
    """Show one update, and apply exactly that commit after the owner confirms it.

    `main` isn't fetched again, so work merged after the display waits for the next run.
    """
    update = show(lab, alias, file, checkout)
    if update is None:
        return
    commit, shown = update
    previous = oid(lab.read()["revision"])
    if not confirmed(commit):
        raise RuntimeError("The commit ID didn't match. Nothing was changed.")
    # The check can turn red while the prompt waits. `apply` repeats the idle check
    # itself, before it touches the Runner VM or takes the snapshot.
    require_passing_check(lab, alias, commit)
    if lifecycle.sandbox_settings(lab, file, commit) != shown:
        raise RuntimeError(
            f"{file} changed while the prompt waited. Nothing was changed. "
            "Run the command again to see the new settings."
        )
    try:
        lifecycle.apply(lab, file, shown=shown)
    except (*lifecycle.UPGRADE_ERRORS, tarfile.TarError) as error:
        raise RuntimeError(
            f"{error}\n{after_failure(lab, previous, commit)}"
        ) from error
    print(
        f"\n{lab.name} now runs {commit}.\n"
        f"If {file} sets `revision`, set it to this commit, or the next `sandbox apply` "
        "goes back to the one in the file."
    )


def after_failure(lab: "Sandbox", previous: str, commit: str) -> str:
    """Name the version the sandbox is on, from the host's own record."""
    # The record comes first: removing the journal can fail after it was written.
    if lab.read()["revision"] == commit:
        return f"{lab.name} now runs {commit}."
    if lab.pending.exists():
        name = lab.name.removeprefix("campo-")
        return (
            f"The update to {commit} is incomplete. Run `./campo sandbox recover "
            f"{name}` to restore the previous version, {previous}."
        )
    return f"{lab.name} is on the previous version, {previous}."
