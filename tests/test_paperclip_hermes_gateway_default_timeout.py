"""Unit tests for the Paperclip Hermes gateway default timeout patch."""

from __future__ import annotations

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
IMAGE_DIR = ROOT / "components/orchestration/paperclip/image"
GATEWAY_DEFAULTS_PATH = (
    ROOT / "components/agent-runtime/hermes/deploy/hermes-gateway.json"
)
PATCH_PATH = IMAGE_DIR / "paperclip-hermes-gateway-default-timeout.patch"
SERIES_PATH = IMAGE_DIR / "series"


def _patch_added_lines(file_path: str) -> str:
    patch = PATCH_PATH.read_text(encoding="utf-8")
    section = patch.split(f"+++ b/{file_path}\n", 1)[1].split("diff --git ", 1)[0]
    return "\n".join(
        line[1:]
        for line in section.splitlines()
        if line.startswith("+") and not line.startswith("+++")
    )


def test_default_gateway_timeout_matches_patch_and_stays_below_day_ceiling() -> None:
    defaults = json.loads(GATEWAY_DEFAULTS_PATH.read_text(encoding="utf-8"))
    timeout = defaults["stack_hermes_gateway_timeout_seconds"]
    assert timeout == 28800
    assert timeout < 24 * 60 * 60

    series = SERIES_PATH.read_text(encoding="utf-8").splitlines()
    assert "paperclip-hermes-gateway-default-timeout.patch reporting-line" in series

    constants = _patch_added_lines(
        "packages/adapters/hermes/src/gateway/shared/constants.ts"
    )
    assert "export const DEFAULT_TIMEOUT_SEC = 28_800;" in constants
    assert "600" not in constants

    docs = _patch_added_lines("packages/adapters/hermes/src/gateway/index.ts")
    assert "- timeoutSec (number): defaults to 28800." in docs
    assert "600" not in docs

    ui = _patch_added_lines("ui/src/adapters/hermes-gateway/config-fields.tsx")
    assert "const DEFAULT_TIMEOUT_SEC = 28_800;" in ui
    assert "600" not in ui
