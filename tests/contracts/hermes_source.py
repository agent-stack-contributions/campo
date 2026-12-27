"""Prepare a scratch copy of the Hermes paths that Campo patches."""

import json
import re
import shutil
from pathlib import Path

from control_plane.sandbox import cache
from tests.conftest import REPO_ROOT, Hermetic

SERIES = REPO_ROOT / cache.PATCH_SERIES[0]
PINS = REPO_ROOT / "components/build/pins.env"


def require_revision(source: Path) -> None:
    """Reject a stale image before blaming a patch for a mismatch."""
    stamp = source / "install-stamp.json"
    assert stamp.is_file(), f"Missing {stamp}; stage the pinned Hermes base image"
    pin = next(
        line.split("=", 1)[1]
        for line in PINS.read_text().splitlines()
        if line.startswith("HERMES_BASE_REVISION=")
    )
    actual = json.loads(stamp.read_text()).get("commit")
    assert actual == pin, (
        f"Hermes source is {actual}, but this commit pins {pin}; rebuild the check image"
    )


def series_for(variant: str) -> tuple[Path, ...]:
    """Use the same order and variant selection as the runtime image build."""
    return tuple(
        SERIES.with_name(name)
        for name, *variants in cache.patch_entries(SERIES.read_bytes())
        if variant in variants
    )


def touched_paths(patches: tuple[Path, ...]) -> set[Path]:
    """Find both names of each file, including additions, removals and renames."""
    paths = set()
    for patch in patches:
        names = re.findall(r"^diff --git a/(.+?) b/(.+)$", patch.read_text(), re.M)
        assert names, f"No paths found in {patch.name}"
        for name in (name for pair in names for name in pair):
            path = Path(name)
            assert not path.is_absolute(), patch.name
            assert ".." not in path.parts, patch.name
            paths.add(path)
    return paths


def overlay(source: Path, target: Path, touched: set[Path]) -> None:
    """Copy patch targets; link untouched paths so imports see the full tree."""
    target.mkdir()
    parents = {path.parent for path in touched}
    for entry in source.iterdir():
        if entry.name == ".git":
            continue
        relative = Path(entry.name)
        dest = target / relative
        if relative in touched:
            shutil.copyfile(entry, dest)
        elif any(
            relative == parent or relative in parent.parents for parent in parents
        ):
            overlay(
                entry,
                dest,
                {
                    path.relative_to(relative)
                    for path in touched
                    if path.is_relative_to(relative)
                },
            )
        elif relative.name == "__init__.py" and entry.is_file():
            # Package imports must resolve to this overlay, not through a symlink
            # to the live Hermes tree and past the patched modules beside it.
            shutil.copyfile(entry, dest)
        else:
            dest.symlink_to(entry)


def apply_series(hermetic: Hermetic, target: Path, patches: tuple[Path, ...]) -> None:
    """Apply one patch at a time so Git names the broken patch and path."""
    # Match the image build: Git checks context with no fuzzy patch fallback.
    git_env = {"GIT_CONFIG_NOSYSTEM": "1", "LC_ALL": "C"}
    init = hermetic.run(["git", "init", "-q"], cwd=target, timeout=10, env=git_env)
    assert init.returncode == 0, init.stderr
    for patch in patches:
        result = hermetic.run(
            ["git", "apply", str(patch)],
            cwd=target,
            timeout=10,
            env=git_env,
        )
        assert result.returncode == 0, f"{patch.name}: {result.stderr.strip()}"
