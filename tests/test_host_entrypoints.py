import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        (
            [sys.executable, "-m", "control_plane.host.feedback"],
            "{serve,review,publish,discard,resolve,clear-discarded}",
        ),
        (
            [sys.executable, "-m", "control_plane.host.discussions_cli"],
            "campo discuss: error:",
        ),
        ([sys.executable, "-m", "control_plane.host.scorecard"], "--paperclip-url"),
        (
            [sys.executable, "-m", "control_plane.host.delivery_targets"],
            "--targets-json",
        ),
        (["./campo", "host"], "campo host: error:"),
        (["./campo", "discuss"], "campo discuss: error:"),
    ],
)
def test_host_commands_reject_missing_arguments(
    command: list[str], expected: str
) -> None:
    result = subprocess.run(  # noqa: S603 -- fixed commands from this checkout
        command, cwd=ROOT, capture_output=True, text=True, timeout=30, check=False
    )
    assert result.returncode == 2, result.stderr
    assert expected in result.stderr
