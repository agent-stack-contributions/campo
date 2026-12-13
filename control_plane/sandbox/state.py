"""Versioned layout of the host sandbox record, with ordered migrations.

Only the host record that `Sandbox.read()` loads (`<name>.json`) is versioned.
Guest private files (model.json, model routes, policy.json) are regenerated from
the request on every apply, so they carry no version.

A record without `state_version` is version 1, the M2 layout. `migrate` is pure:
it copies its input, runs one step per version in order and stamps the result.
Read-only commands migrate in memory. A successful apply persists the result,
after saving the previous file once as `<name>.json.v<old>.bak`.
"""

import copy
import shutil
from collections.abc import Callable
from pathlib import Path
from typing import Any

CURRENT = 3
NEWER = "this sandbox was written by a newer Campo; upgrade Campo"


def version(raw: dict[str, Any]) -> int:
    value = raw.get("state_version", 1)
    if type(value) is not int or value < 1:
        raise ValueError("Saved sandbox state_version must be a positive integer.")
    return value


def v1_to_v2(raw: dict[str, Any]) -> dict[str, Any]:
    # M2 records kept the VM base at the top level. State the layout explicitly so
    # settings.applied() reads the same values without a legacy fallback.
    if "vm" not in raw:
        from control_plane.sandbox.settings import DEFAULT_VM

        raw["vm"] = DEFAULT_VM | {"base": raw.pop("base", None)}
    return raw


def v2_to_v3(raw: dict[str, Any]) -> dict[str, Any]:
    # No tools or grants were applied by older Campo versions.
    return raw | {"project_tools": {}}


MIGRATIONS: dict[int, Callable[[dict[str, Any]], dict[str, Any]]] = {
    1: v1_to_v2,
    2: v2_to_v3,
}


def migrate(raw: dict[str, Any]) -> dict[str, Any]:
    current = version(raw)
    if current > CURRENT:
        raise RuntimeError(f"Saved sandbox state_version {current}: {NEWER}.")
    result = copy.deepcopy(raw)
    while current < CURRENT:
        result = MIGRATIONS[current](result)
        current += 1
    result["state_version"] = CURRENT
    return result


def backup(path: Path) -> Path | None:
    """Keep the on-disk record once before the first write at a new version."""
    if not path.is_file():
        return None
    import json

    old = version(json.loads(path.read_text()))
    if old >= CURRENT:
        return None
    saved = path.with_name(f"{path.name}.v{old}.bak")
    if not saved.exists():
        shutil.copy2(path, saved)
    return saved
