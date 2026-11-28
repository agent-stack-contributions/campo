"""Check the owner's exact-head review using read-only GitHub API snapshots.

The native code-owner rule is a separate, server-side requirement. This check
preserves literal commit binding, including pushes that leave the diff unchanged.
"""

import argparse
import fnmatch
import json
from pathlib import Path
from typing import Any


def assess(
    pull: dict[str, Any],
    files: list[dict[str, Any]],
    reviews: list[dict[str, Any]],
    policy: dict[str, Any],
    expected_head: str,
) -> str:
    """Return a clear result or fail closed on stale or incomplete evidence."""
    if pull["head"]["sha"] != expected_head or pull["state"] != "open":
        raise ValueError("The PR changed or closed; use the current revision's check")
    if len(files) != pull["changed_files"]:
        raise ValueError("Incomplete changed-file evidence; owner review is held")
    paths = {
        path
        for row in files
        for path in (row["filename"], row.get("previous_filename", row["filename"]))
    }
    protected = sorted(
        path
        for path in paths
        if any(
            fnmatch.fnmatchcase(path, pattern)
            for pattern in policy["owner_review_paths"]
        )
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
    files = [
        row
        for page in json.loads((directory / "files.json").read_text())
        for row in page
    ]
    reviews = [
        row
        for page in json.loads((directory / "reviews.json").read_text())
        for row in page
    ]
    policy = json.loads(
        Path(__file__).with_name("owner-review-policy.json").read_text()
    )
    try:
        print(assess(pull, files, reviews, policy, args.expected_head))
    except ValueError as error:
        raise SystemExit(str(error)) from error


if __name__ == "__main__":
    main()
