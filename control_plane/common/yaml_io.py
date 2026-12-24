"""Safe YAML loading, schema helpers, and atomic private file writes."""

import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any


def read_yaml(path: Path) -> object:
    """Load a YAML file with `parse_yaml`."""
    return parse_yaml(path.read_text(encoding="utf-8"), str(path))


def parse_yaml(text: str, source: str) -> object:
    """Load YAML with ruamel.yaml safe mode so duplicate keys are rejected."""
    try:
        from ruamel.yaml import YAML
        from ruamel.yaml.error import YAMLError
    except ImportError as error:
        raise RuntimeError(
            "Set up the checkout's Python environment using the sandbox guide "
            "(docs/sandbox.md)."
        ) from error
    try:
        return YAML(typ="safe").load(text)
    except YAMLError:
        # YAML exceptions can quote secret-adjacent input; never log file contents.
        raise ValueError(
            f"Invalid YAML in {source} (syntax or duplicate fields)"
        ) from None


def mapping(value: object, keys: set[str], label: str) -> dict[str, Any]:
    """Validate that `value` is a dict whose keys are a subset of `keys`."""
    if not isinstance(value, dict) or value.keys() - keys:
        raise ValueError(f"Invalid {label} mapping (unknown fields or not a mapping)")
    return value


def integer(value: object, low: int, high: int, label: str) -> None:
    """Validate an exact int (excluding bool) within `[low, high]`."""
    if type(value) is not int or not low <= value <= high:
        raise ValueError(f"{label} must be an integer between {low} and {high}")


def file_ref(value: object, directory: Path, label: str) -> str:
    """Validate a path string (no control chars) and resolve it against `directory`."""
    if not isinstance(value, str) or not value or any(ord(c) < 32 for c in value):
        raise ValueError(f"{label} must be a file path")
    return str((directory / value).absolute())


def atomic_write_text(path: Path, text: str, *, mode: int = 0o600) -> None:
    """Atomically write `text` to `path` with explicit permissions (no chmod window)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(
        "w", encoding="utf-8", dir=path.parent, delete=False
    ) as handle:
        temporary = Path(handle.name)
        try:
            os.fchmod(handle.fileno(), mode)
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def atomic_write_json(path: Path, value: object, *, mode: int = 0o600) -> None:
    """Atomically write pretty-printed JSON to `path` with explicit permissions."""
    atomic_write_text(
        path, json.dumps(value, indent=2, sort_keys=True) + "\n", mode=mode
    )


def write_private_once(path: Path, content: str) -> bool:
    """Create a 0600 file only if it does not exist; never rotate existing secrets."""
    if path.exists():
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(content)
    return True


def read_private(path: Path) -> str | None:
    """Return stripped text of a private file, or None when absent or empty."""
    try:
        return path.read_text(encoding="utf-8").strip() or None
    except FileNotFoundError:
        return None
