"""The secret scanner (gitleaks) allowance for made-up test values stays narrow."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from tests.test_field_feedback_cli import varied_planted_token

ROOT = Path(__file__).resolve().parents[1]
REDACTION_TEST = "tests/test_paperclip_stream_redaction.py"


def scan(folder: Path) -> int:
    """Scan a folder with the repository's rules; 0 is clean, 1 is a finding."""
    tool = shutil.which("gitleaks")
    assert tool
    return subprocess.run(  # noqa: S603 -- pinned scanner, fixed argument vector
        [tool, "dir", "-c", str(ROOT / ".gitleaks.toml"), "--no-banner", "."],
        cwd=folder,
        capture_output=True,
        check=False,
        # Each scan reads one small file (about 10 KB) and took under 1 s when
        # measured, so 60 s only stops a hung scanner and leaves room for a slow
        # runner. On timeout the scanner is killed and TimeoutExpired fails the
        # test; it never counts as clean. Before changing this limit, time both
        # the clean scan and the planted-secret scan below on a slow runner.
        timeout=60,
    ).returncode


@pytest.mark.skipif(
    shutil.which("gitleaks") is None, reason="pinned gitleaks is not installed"
)
def test_secret_planted_in_the_redaction_test_is_found(tmp_path: Path) -> None:
    copy = tmp_path / REDACTION_TEST
    copy.parent.mkdir()
    shutil.copy(ROOT / REDACTION_TEST, copy)
    assert scan(tmp_path) == 0

    with copy.open("a", encoding="utf-8") as file:
        file.write(f'\ntoken = "{varied_planted_token()}"\n')

    assert scan(tmp_path) == 1
