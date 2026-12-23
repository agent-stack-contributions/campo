"""Exercise dashboardLease and reconcileManagedHermesGateway from the patch."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PATCH = (
    ROOT / "components/orchestration/paperclip/image/paperclip-managed-profile.patch"
)
PROBE = Path(__file__).with_name("dashboard-lease-patch.mjs")


def _added_source(patch_text: str, path: str) -> str:
    section = patch_text.split(f"+++ b/{path}\n", 1)[1]
    if "\ndiff --git " in section:
        section = section.split("\ndiff --git ", 1)[0]
    lines = []
    for line in section.splitlines():
        if line.startswith(("+", " ")):
            lines.append(line[1:])
        elif line.startswith("@@"):
            lines.append("")
    return "\n".join(lines) + "\n"


def test_dashboard_lease_patch_runtime(tmp_path: Path) -> None:
    node = shutil.which("node")
    assert node, "node binary required on PATH"
    module = tmp_path / "hermes-gateway-lifecycle.ts"
    module.write_text(
        _added_source(
            PATCH.read_text(encoding="utf-8"),
            "server/src/services/hermes-gateway-lifecycle.ts",
        ),
        encoding="utf-8",
    )
    result = subprocess.run(  # noqa: S603 -- local probe against patched TypeScript slice
        [node, str(PROBE), str(module)],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "dashboard lease patch probes passed"
