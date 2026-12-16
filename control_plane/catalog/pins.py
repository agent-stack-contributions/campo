"""Read pinned image digests (`components/build/pins.env`) and `config/catalog/`."""

import re
from pathlib import Path
from typing import Any

from control_plane.common.yaml_io import read_yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
_PIN_KEY = re.compile(r"[A-Z][A-Z0-9_]*")


def read_pins(root: Path = REPO_ROOT) -> dict[str, str]:
    """Parse `components/build/pins.env` with duplicate and key-name checks."""
    pins: dict[str, str] = {}
    path = root / "components" / "build" / "pins.env"
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if "=" not in stripped:
            raise ValueError(f"Invalid build pin line: {stripped}")
        key, _, value = stripped.partition("=")
        key = key.strip()
        if key in pins or not _PIN_KEY.fullmatch(key):
            raise ValueError(f"Invalid or repeated build pin: {key}")
        pins[key] = value.strip()
    return pins


def load_component_catalog(root: Path = REPO_ROOT) -> dict[str, Any]:
    """Load `stack_catalog` from `config/catalog/components.yml` using safe YAML."""
    raw = read_yaml(root / "config" / "catalog" / "components.yml")
    if not isinstance(raw, dict) or not isinstance(raw.get("stack_catalog"), dict):
        raise ValueError("config/catalog/components.yml must contain stack_catalog")
    catalog: dict[str, Any] = raw["stack_catalog"]
    return catalog


def pinned_images(root: Path = REPO_ROOT) -> dict[str, str]:
    """Return pinned GHCR Paperclip, Hermes, and Postgres image references."""
    pins = read_pins(root)
    catalog = load_component_catalog(root)
    registry = pins["CAMPO_IMAGE_REGISTRY"]
    paperclip_digest = pins["CAMPO_PAPERCLIP_REPORTING_LINE_IMAGE"]
    hermes_digest = pins.get("CAMPO_HERMES_MANAGED_IMAGE")
    return {
        "paperclip": f"{registry}/paperclip-reporting-line@{paperclip_digest}",
        "paperclip_db": str(catalog["paperclip"]["database_image"]),
        "hermes_managed": (
            f"{registry}/hermes-managed@{hermes_digest}"
            if hermes_digest
            else str(catalog["hermes"]["image"])
        ),
    }
