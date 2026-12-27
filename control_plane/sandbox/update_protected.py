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

# Every file under these folders is inside-only, including new files,
# except the check-image inputs below. The design table originally listed
# ``examples/`` as "all"; that row is corrected here: the two Vale inputs
# copied into the check image stay protected.
INSIDE_ONLY_PREFIXES = (
    "docs/",
    "examples/",
    "tests/",
    "components/agent-runtime/hermes/jobs/",
)

# Check-image inputs: ``components/build/build.sh`` copies both into the
# check image's build context, ``check.Dockerfile`` copies them into the
# image, and ``campo-check`` names them in ``INPUTS`` / ``INPUT_DIRS``.
# Changing them changes what the check runs, so they are not inside-only
# even though they sit under ``examples/``.
CHECK_IMAGE_INPUT_FILE = "examples/repository/.vale.ini"
CHECK_IMAGE_INPUT_PREFIX = "examples/repository/.vale/"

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
KNOWN_STATUSES = frozenset(
    {"added", "modified", "deleted", "renamed", "copied", "typechange"}
)
KNOWN_MODES = frozenset({"100644", "100755", "120000", "160000", "040000"})
# Marks a mode value that is not a known Git mode. It is never a real
# mode, so any change carrying it is protected.
_UNKNOWN_MODE = "?"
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
    """Normalise a Git status word or single letter to a full word.

    Unknown words and non-strings come back as a value outside
    :data:`KNOWN_STATUSES` (``""`` for non-strings), so ``is_protected``
    treats them as protected instead of guessing a status.
    """
    if not isinstance(status, str):
        return ""
    word = status.strip().lower()
    return _STATUS_ALIASES.get(word, word)


def _int_mode(mode: int) -> str | None:
    """Normalise an integer mode, reading it as octal or decimal digits."""
    if mode == 0:
        return None
    if mode < 0:
        return _UNKNOWN_MODE
    octal = format(mode, "o").zfill(6)
    if octal in KNOWN_MODES:
        return octal
    return str(mode) if str(mode) in KNOWN_MODES else _UNKNOWN_MODE


def _str_mode(mode: str) -> str | None:
    """Normalise a string mode such as ``"100644"`` or ``"0o120000"``."""
    text = mode.strip()
    if text in ("", "0", "000000"):
        return None
    if text.lower().startswith("0o"):
        try:
            value = int(text, 8)
        except ValueError:
            return _UNKNOWN_MODE
        canonical = format(value, "o").zfill(6)
        return canonical if canonical in KNOWN_MODES else _UNKNOWN_MODE
    if text.isdigit():
        canonical = text.zfill(6)
        return canonical if canonical in KNOWN_MODES else _UNKNOWN_MODE
    return _UNKNOWN_MODE


def _normalize_mode(mode: object) -> str | None:
    """Normalise a Git mode to a six-digit string, or None for no side.

    ``"000000"`` (and ``0``) mean the file does not exist on that side,
    as in ``git diff --raw`` output for additions and deletions, so they
    become None. Integers are read as the octal mode they may encode
    (``0o120000``) or as the decimal digits of a mode (``100644``).
    Anything else comes back as :data:`_UNKNOWN_MODE`, so the change is
    protected rather than guessed at.
    """
    if mode is None:
        return None
    if isinstance(mode, bool):
        return _UNKNOWN_MODE
    if isinstance(mode, int):
        return _int_mode(mode)
    if isinstance(mode, str):
        return _str_mode(mode)
    return _UNKNOWN_MODE


def _components_readme(path: str) -> bool:
    """Whether a components README is inside-only, outside image folders."""
    return (
        path.startswith("components/")
        and path.rsplit("/", 1)[-1] == "README.md"
        and not path.startswith(IMAGE_PREFIXES)
    )


def _is_check_image_input(path: str) -> bool:
    """Whether a path is a check-image input, hence always protected."""
    return path == CHECK_IMAGE_INPUT_FILE or path.startswith(CHECK_IMAGE_INPUT_PREFIX)


def _directory_covered(path: str) -> bool:
    """Whether a directory-all rule (or the components README rule) covers it."""
    return not _is_check_image_input(path) and (
        path.startswith(INSIDE_ONLY_PREFIXES) or _components_readme(path)
    )


def _inside_only_path(path: str) -> bool:
    """Whether one path, on its own, is on the inside-only list."""
    if path == "control_plane/sandbox/update_protected.py" or _is_check_image_input(
        path
    ):
        return False
    if path.startswith(FEATURE_TEST_PREFIX):
        return False
    return path in INSIDE_ONLY_FILES or _directory_covered(path)


def _mode_problem(item: ChangedPath) -> bool:
    """Whether the modes are unknown, special, or in an impossible shape."""
    for mode in (item.old_mode, item.new_mode):
        if mode is not None and mode not in KNOWN_MODES:
            return True
        if mode in (_SYMLINK_MODE, _SUBMODULE_MODE):
            return True
    # An addition has no old side and a deletion no new side
    # (``000000`` has already become None), and any other status needs
    # both sides, so a lone mode is incomplete data.
    if item.status == "added" and item.old_mode is not None:
        return True
    if item.status == "deleted" and item.new_mode is not None:
        return True
    if item.status not in ("added", "deleted") and (item.old_mode is None) != (
        item.new_mode is None
    ):
        return True
    return bool(item.old_mode and item.new_mode and item.old_mode != item.new_mode)


def _rename_shape_problem(item: ChangedPath) -> bool:
    """Whether a rename/copy lacks its other side, or another status has one."""
    if item.status in ("renamed", "copied"):
        return not item.previous_path
    return bool(item.previous_path)


def _both_paths_inside(item: ChangedPath) -> bool:
    """Whether every side of the change is on the inside-only list."""
    paths = [item.path]
    if item.previous_path:
        paths.append(item.previous_path)
    return all(
        (clean := _normalize(path)) is not None and _inside_only_path(clean)
        for path in paths
    )


def _creation_paths_ok(item: ChangedPath) -> bool:
    """Whether an add/rename/copy lands only under directory-all rules.

    An exact entry names an existing file, so claiming to add it, or to
    rename or copy onto (or away from) it, is protected. The same holds
    for the source side of a rename or copy.
    """
    if item.status not in ("added", "renamed", "copied"):
        return True
    clean = _normalize(item.path)
    if clean is None or not _directory_covered(clean):
        return False
    if item.status not in ("renamed", "copied"):
        return True
    clean_previous = _normalize(item.previous_path) if item.previous_path else None
    return clean_previous is not None and _directory_covered(clean_previous)


def is_protected(change: ChangedPath | Mapping[str, Any] | str) -> bool:
    """Whether a change counts as protected and needs the owner's reading.

    A change is protected when either side of a rename is protected, when
    it is a new file outside a directory-all rule, a symbolic link, a
    submodule, a type change, or a mode change, or when its path is not on
    the inside-only list at all. Anything malformed fails closed.
    """
    item = _coerce(change)
    # Unknown statuses and modes fail closed: only the known Git
    # statuses and modes above may be judged inside-only.
    if item.status not in KNOWN_STATUSES:
        return True
    if item.is_symlink or item.status == "typechange":
        return True
    if _mode_problem(item) or _rename_shape_problem(item):
        return True
    return not _both_paths_inside(item) or not _creation_paths_ok(item)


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
        # Normalise here too: callers may hand a ChangedPath directly,
        # and its status and modes may be unnormalised (``"T"``,
        # integer modes) just like a mapping's.
        return ChangedPath(
            path=change.path,
            previous_path=change.previous_path,
            status=_status(change.status),
            old_mode=_normalize_mode(change.old_mode),
            new_mode=_normalize_mode(change.new_mode),
            is_symlink=bool(change.is_symlink),
        )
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
        status=_status(change["status"]) if "status" in change else "modified",
        old_mode=_normalize_mode(change.get("old_mode")),
        new_mode=_normalize_mode(change.get("new_mode")),
        is_symlink=bool(change.get("is_symlink", False)),
    )
