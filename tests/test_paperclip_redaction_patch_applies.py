"""The redaction patch must apply to the Paperclip lines it changes.

The fixture holds those lines, by file and line number, as they were in the
patch that built the pinned image. It is not the whole source tree: the image
build is still the only full check. After a Paperclip base change, or when the
patch touches new lines, copy them from the pinned source into the fixture.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PATCH = ROOT / (
    "components/orchestration/paperclip/image/"
    "paperclip-secret-redaction-boundaries.patch"
)
FIXTURE = ROOT / "tests/fixtures/paperclip_redaction_patch_source.json"


def test_redaction_patch_applies_to_the_source_lines(tmp_path: Path) -> None:
    for name, hunks in json.loads(FIXTURE.read_text()).items():
        lines: list[str] = []
        for start, hunk in sorted(hunks.items(), key=lambda item: int(item[0])):
            lines += [""] * (int(start) - 1 - len(lines)) + hunk
        target = tmp_path / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("\n".join(lines) + "\n")

    result = subprocess.run(  # noqa: S603
        ["git", "apply", "--verbose", str(PATCH)],  # noqa: S607
        cwd=tmp_path,
        env={"GIT_CEILING_DIRECTORIES": str(tmp_path.parent), "PATH": "/usr/bin:/bin"},
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert (tmp_path / "server/src/secret-redaction-helpers.ts").is_file()
