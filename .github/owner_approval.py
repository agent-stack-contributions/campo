"""Check the owner's exact-head review of a pull request.

The workflow runs this file, its policy, CODEOWNERS and ``update_protected.py``
from the pull request's base commit, so a pull request can't change its own
check. The changed files come from Git, because GitHub's file list has no modes.

Every path needs the owner unless it is on the policy's ``merge_paths`` list.

The native code-owner rule is a separate, server-side requirement. This check
preserves literal commit binding, including pushes that leave the diff unchanged.
"""

import argparse
import fnmatch
import json
import runpy
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
# Load the one file, not the package, so no other repository code runs.
PROTECTED = runpy.run_path(
    str(ROOT / "control_plane/sandbox/update_protected.py"),
    run_name="update_protected",
)
STATUSES = {"A": "added", "M": "modified", "D": "deleted", "R": "renamed"}
# Executable files, symbolic links and submodules never merge without the owner.
PLAIN_MODES = {"000000", "100644"}


def git(*args: str) -> str:
    """Run Git in the base checkout; any failure fails the check."""
    return subprocess.run(  # noqa: S603 -- fixed program, commit IDs from GitHub
        ["git", "--no-replace-objects", "-C", str(ROOT), *args],  # noqa: S607
        check=True,
        capture_output=True,
        text=True,
        errors="surrogateescape",
    ).stdout


def changes(
    base: str, head: str, *, read: Callable[..., str] = git
) -> list[dict[str, str]]:
    """List what the head changes since its merge base, without checking it out."""
    bases = read("merge-base", "--all", base, head).split()
    if len(bases) != 1:
        # With several merge bases, one diff can leave out part of the merge.
        raise ValueError("No single merge base; update the branch from its base")
    fields = iter(
        read(
            "diff",
            "--raw",
            "-z",
            "-M",
            "--no-abbrev",
            # A .gitmodules setting must not hide a submodule change.
            "--ignore-submodules=none",
            bases[0],
            head,
            "--",
        ).split("\0")
    )
    rows = []
    for info in fields:
        if not info:
            continue
        old_mode, new_mode, _, _, status = info.removeprefix(":").split(" ")
        row = {"status": STATUSES.get(status[0], status), "old_mode": old_mode}
        row["new_mode"] = new_mode
        if status.startswith("R"):
            row["previous_path"] = next(fields)
        row["path"] = next(fields)
        rows.append(row)
    return rows


def matches(path: str, pattern: str) -> bool:
    """Match one CODEOWNERS pattern, holding more rather than less when unsure."""
    anchored = "/" in pattern.rstrip("/")
    parts = path.split("/")
    names = (
        ["/".join(parts[: end + 1]) for end in range(len(parts))] if anchored else parts
    )
    return any(fnmatch.fnmatchcase(name, pattern.strip("/")) for name in names)


def named_owner_patterns(codeowners: str) -> list[str]:
    """Return CODEOWNERS lines that name an owner, apart from the catch-all."""
    rows = [line.split("#")[0].split() for line in codeowners.splitlines()]
    return [row[0] for row in rows if len(row) > 1 and row[0] != "*"]


def held(change: dict[str, str], policy: dict[str, Any]) -> bool:
    """Whether a change needs the owner: protected unless every rule lets it pass."""
    if PROTECTED["is_protected"](change):
        return True
    if not {change["old_mode"], change["new_mode"]} <= PLAIN_MODES:
        return True
    return any(
        any(fnmatch.fnmatchcase(path, item) for item in policy["owner_review_paths"])
        or any(matches(path, item) for item in policy["codeowners_paths"])
        or not any(fnmatch.fnmatchcase(path, item) for item in policy["merge_paths"])
        for path in (change["path"], change.get("previous_path", change["path"]))
    )


def assess(
    pull: dict[str, Any],
    files: list[dict[str, str]],
    reviews: list[dict[str, Any]],
    policy: dict[str, Any],
    expected_head: str,
) -> str:
    """Return a clear result or fail closed on stale or incomplete evidence."""
    if pull["head"]["sha"] != expected_head or pull["state"] != "open":
        raise ValueError("The PR changed or closed; use the current revision's check")
    protected = sorted(
        {
            path
            for row in files
            if held(row, policy)
            for path in (row.get("previous_path"), row["path"])
            if path
        }
    )
    if not protected:
        return "No owner-controlled paths changed; independent verification remains required"
    decisions = sorted(
        (
            row
            for row in reviews
            if (
                row["user"]["login"] == policy["owner_login"]
                and row["state"] in {"APPROVED", "CHANGES_REQUESTED", "DISMISSED"}
            )
        ),
        key=lambda row: row["id"],
    )
    latest = decisions[-1] if decisions else {}
    if latest.get("state") != "APPROVED" or latest.get("commit_id") != expected_head:
        raise ValueError(
            "Awaiting "
            + policy["owner_login"]
            + " approval of commit "
            + expected_head
            + ". Approve in GitHub; this check reruns automatically. Protected paths: "
            + ", ".join(protected)
        )
    return "Owner approved this exact commit: " + expected_head


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--snapshot", type=Path, required=True)
    parser.add_argument("--expected-head", required=True)
    args = parser.parse_args()
    directory = args.snapshot
    pull = json.loads((directory / "pull.json").read_text())
    reviews = [
        row
        for page in json.loads((directory / "reviews.json").read_text())
        for row in page
    ]
    policy = json.loads(
        Path(__file__).with_name("owner-review-policy.json").read_text()
    )
    codeowners = (ROOT / ".github/CODEOWNERS").read_text()
    policy["codeowners_paths"] = named_owner_patterns(codeowners)
    try:
        checked_out = git("rev-parse", "HEAD").strip()
        if checked_out != pull["base"]["sha"]:
            raise ValueError(
                "Checked-out base commit does not match pull request base SHA; "
                "rerun against the current base"
            )
        files = changes(pull["base"]["sha"], args.expected_head)
        print(assess(pull, files, reviews, policy, args.expected_head))
    except ValueError as error:
        raise SystemExit(str(error)) from error


if __name__ == "__main__":
    main()
