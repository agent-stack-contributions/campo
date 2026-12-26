"""Bring the sandbox's Forgejo `main` into the host checkout as Git data only.

The planned `campo sandbox update` command compares and applies this commit. Fetching
never checks it out: files, index, branches and hooks of the host checkout stay as they
are, and nothing from the commit runs.
"""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING

from control_plane.sandbox.handoff import (
    RESULT_REF,
    export_branch,
    exportable,
    git,
    git_ancestor,
    oid,
)
from control_plane.sandbox.release import ROOT

if TYPE_CHECKING:
    from control_plane.sandbox.instance import Sandbox

# One ref per sandbox keeps the newest fetched commit safe from Git's cleanup. It is
# outside refs/heads and refs/remotes, so it never shows up as a branch.
UPDATE_REFS = "refs/campo/update/"


def fetch_main(lab: "Sandbox", alias: str, checkout: Path = ROOT) -> str:
    """Store the current `main` of a sandbox repository in the checkout's Git data.

    Return its commit ID. Refuse, and store nothing, unless `main` contains both the
    applied revision and the commit that the host checkout is on.
    """
    base, operation = exportable(lab, alias)
    commit = oid(json.loads(lab.repo("head", alias, base, operation))["head"])
    required = {
        "the applied revision": oid(lab.read()["revision"]),
        "the host checkout": oid(git(checkout, "rev-parse", "--verify", "HEAD")),
    }
    with TemporaryDirectory() as temp:
        scratch = Path(temp) / "verified.git"
        scratch.mkdir()
        # The export refuses if `main` moved since the read above.
        export_branch(lab, alias, ("main", commit), Path(temp), scratch)
        # Ask the scratch repository, which holds only the exported history. Local
        # replacement refs or a shallow host checkout can't change the answer there.
        for label, revision in required.items():
            if not git_ancestor(scratch, revision, commit):
                raise RuntimeError(
                    f"{alias} main at {commit} doesn't contain {label} ({revision}). "
                    "Its history was rewritten, or that commit was never merged. "
                    "Nothing was stored."
                )
        git(
            checkout,
            "fetch",
            "--no-tags",
            "--no-write-fetch-head",
            "--no-auto-maintenance",
            "--no-recurse-submodules",
            "--",
            str(scratch),
            # Forced: this ref only names the newest accepted fetch.
            f"+{RESULT_REF}:{UPDATE_REFS}{lab.name}",
        )
    return commit
