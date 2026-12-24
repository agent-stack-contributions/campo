"""The inside-only list for applying merged work to the sandbox (INT-011, step 1).

A file is inside-only only if it is on the list below. Everything else is
protected, including new files, unknown paths, symbolic links, submodules
and file mode changes. The owner reads protected changes before they are
applied; inside-only changes may be applied without that reading.

This module is the list. The host imports it from the running checkout, so
a candidate commit that edits this module cannot widen the list for a
running command: that edit is only seen after the owner reads it and the
host checkout is updated. Never import or read this file from a candidate
commit, a fetched bundle, or ``git show`` on a new revision.
"""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

# Exact files that may be applied without the owner's reading. Directory
# entries below cover every file under them instead.
INSIDE_ONLY_FILES = frozenset(
    {
        "control_plane/routing/availability.py",
        "control_plane/routing/pauses.py",
        "control_plane/routing/router.py",
        "control_plane/routing/standby.py",
        "control_plane/delivery/pool.py",
        "control_plane/delivery/pr_checklist.py",
        "control_plane/delivery/reconcile.py",
        "control_plane/delivery/routing.py",
        "control_plane/sandbox/doctor.py",
        "control_plane/sandbox/doctor_compute.py",
        "control_plane/sandbox/doctor_experiments.py",
        "control_plane/sandbox/doctor_models.py",
        "control_plane/sandbox/doctor_tools.py",
        "control_plane/sandbox/worker_files.py",
        "README.md",
        "CHANGELOG.md",
        "CONTRIBUTING.md",
        "AGENTS.md",
    }
)

# Every file under these folders is inside-only, including new files.
INSIDE_ONLY_PREFIXES = (
    "docs/",
    "examples/",
    "tests/",
    "components/agent-runtime/hermes/jobs/",
)

# ``components/**/README.md`` is inside-only, except in the image folders
# the build VM runs. Those folders stay protected.
IMAGE_PREFIXES = (
    "components/build/",
    "components/orchestration/paperclip/image/",
    "components/orchestration/paperclip/cli/",
    "components/agent-runtime/hermes/image/",
)

# The list itself and the tests of this feature stay protected even though
# ``tests/`` is inside-only. Later steps of this feature follow the same
# ``tests/test_sandbox_update`` naming and stay protected for the same reason.
FEATURE_TEST_PREFIX = "tests/test_sandbox_update"

_SYMLINK_MODE = "120000"
_SUBMODULE_MODE = "160000"
_STATUS_ALIASES = {
    "a": "added",
    "m": "modified",
    "d": "deleted",
    "r": "renamed",
    "c": "copied",
    "t": "typechange",
}


@dataclass(frozen=True)
class ChangedPath:
    """One changed path, with both sides of a rename when there is one.

    ``path`` is the new path (the old path for a deletion). ``old_mode``
    and ``new_mode`` are Git modes such as ``"100644"``; either may be
    absent when the caller does not have that side.
    """

    path: str
    previous_path: str | None = None
    status: str = "modified"
    old_mode: str | None = None
    new_mode: str | None = None
    is_symlink: bool = False


def _normalize(path: object) -> str | None:
    """Return a clean repository-relative path, or None if it is unsafe."""
    if not isinstance(path, str) or not path or "\x00" in path or "\\" in path:
        return None
    if path.startswith("/") or any(part in ("", ".", "..") for part in path.split("/")):
        return None
    return path


def _status(status: object) -> str:
    """Normalise a Git status word or single letter to a full word."""
    if isinstance(status, str):
        return _STATUS_ALIASES.get(status.lower(), status.lower())
    return "modified"


def _components_readme(path: str) -> bool:
    """Whether a components README is inside-only, outside image folders."""
    return (
        path.startswith("components/")
        and path.rsplit("/", 1)[-1] == "README.md"
        and not path.startswith(IMAGE_PREFIXES)
    )


def _directory_covered(path: str) -> bool:
    """Whether a directory-all rule (or the components README rule) covers it."""
    return path.startswith(INSIDE_ONLY_PREFIXES) or _components_readme(path)


def _inside_only_path(path: str) -> bool:
    """Whether one path, on its own, is on the inside-only list."""
    if path == "control_plane/sandbox/update_protected.py":
        return False
    if path.startswith(FEATURE_TEST_PREFIX):
        return False
    return path in INSIDE_ONLY_FILES or _directory_covered(path)


def is_protected(change: ChangedPath | Mapping[str, Any] | str) -> bool:
    """Whether a change counts as protected and needs the owner's reading.

    A change is protected when either side of a rename is protected, when
    it is a new file outside a directory-all rule, a symbolic link, a
    submodule, a type change, or a mode change, or when its path is not on
    the inside-only list at all. Anything malformed fails closed.
    """
    item = _coerce(change)
    if item.is_symlink or item.status == "typechange":
        return True
    if item.old_mode in (_SYMLINK_MODE, _SUBMODULE_MODE) or (
        item.new_mode in (_SYMLINK_MODE, _SUBMODULE_MODE)
    ):
        return True
    if item.old_mode and item.new_mode and item.old_mode != item.new_mode:
        return True
    paths = [item.path]
    if item.previous_path:
        paths.append(item.previous_path)
    for path in paths:
        clean = _normalize(path)
        if clean is None or not _inside_only_path(clean):
            return True
    # A new file is only inside-only under a directory-all rule: an exact
    # entry names an existing file, so claiming to add it is protected.
    if item.status == "added":
        clean = _normalize(item.path)
        if clean is None or not _directory_covered(clean):
            return True
    return False


def sort_changed_paths(
    changes: Iterable[ChangedPath | Mapping[str, Any] | str],
) -> list[ChangedPath]:
    """Sort changed paths with protected ones first, then inside-only ones.

    Each group is sorted by path, then by previous path, so the order is
    stable for the same input. The list used is this module's, imported
    from the running checkout.
    """
    items = [_coerce(change) for change in changes]
    return sorted(
        items,
        key=lambda item: (not is_protected(item), item.path, item.previous_path or ""),
    )


def _coerce(change: ChangedPath | Mapping[str, Any] | str) -> ChangedPath:
    """Turn a plain path or a mapping into a :class:`ChangedPath`."""
    if isinstance(change, ChangedPath):
        return change
    if isinstance(change, str):
        return ChangedPath(path=change)
    path = change.get("path") or change.get("new_path") or change.get("filename") or ""
    previous = (
        change.get("previous_path")
        or change.get("old_path")
        or change.get("previous_filename")
    )
    return ChangedPath(
        path=str(path),
        previous_path=str(previous) if previous else None,
        status=_status(change.get("status", "modified")),
        old_mode=str(change["old_mode"]) if change.get("old_mode") else None,
        new_mode=str(change["new_mode"]) if change.get("new_mode") else None,
        is_symlink=bool(change.get("is_symlink", False)),
    )
