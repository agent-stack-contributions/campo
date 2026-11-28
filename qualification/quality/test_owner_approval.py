"""Exact owner binding supplements the native CODEOWNERS rule."""

import runpy
from pathlib import Path

import pytest

ASSESS = runpy.run_path(str(Path(__file__).parents[2] / ".github/owner_approval.py"))[
    "assess"
]
HEAD = "a" * 40
POLICY = {"owner_login": "owner", "owner_review_paths": [".github/*", "requirements*"]}
PULL = {"head": {"sha": HEAD}, "state": "open", "changed_files": 1}
FILES = [{"filename": ".github/workflows/example.yml"}]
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


def test_rename_out_of_protected_directory_holds() -> None:
    renamed = [
        {"filename": "docs/example.md", "previous_filename": FILES[0]["filename"]}
    ]
    with pytest.raises(ValueError, match="Awaiting owner approval"):
        ASSESS(PULL, renamed, [], POLICY, HEAD)


def test_ordinary_change_needs_no_human_approval() -> None:
    assert "No owner-controlled" in ASSESS(
        PULL, [{"filename": "src/example.py"}], [], POLICY, HEAD
    )


@pytest.mark.parametrize(
    "pull",
    [
        PULL | {"changed_files": 2},
        PULL | {"state": "closed"},
        PULL | {"head": {"sha": "b" * 40}},
    ],
)
def test_incomplete_or_changed_snapshot_holds(pull: dict[str, object]) -> None:
    with pytest.raises(ValueError, match=r"changed or closed|Incomplete changed-file"):
        ASSESS(pull, FILES, [APPROVAL], POLICY, HEAD)
