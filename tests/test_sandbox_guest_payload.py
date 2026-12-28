"""The guest drain bundle runs standalone, with no Campo checkout on sys.path."""

import subprocess
import sys

import pytest

from control_plane.sandbox import update_idle


@pytest.mark.parametrize(
    ("action", "args"),
    [
        ("cancel", ["60"]),
        ("idle", ["0"]),
        ("idle-skip-runs", ["0"]),
        ("hold", ["0"]),
        ("seal", ["0"]),
        ("release", ["0"]),
    ],
)
def test_guest_payload_runs_standalone_outside_the_checkout(tmp_path, action, args):
    # Run the exact bytes run_guest sends, with no checkout on sys.path.
    # A missing password file makes cancel and the hold actions return
    # early; idle and a hold action with Docker present may exit 1, but none
    # may fail to import control_plane.
    done = subprocess.run(  # noqa: S603 -- fixed interpreter and guest payload
        [sys.executable, "-I", "-", action, str(tmp_path / "missing-password"), *args],
        input=update_idle.guest_payload(),
        capture_output=True,
        cwd=str(tmp_path),
        timeout=30,
        check=False,
    )
    assert done.returncode in (0, 1), done.stderr.decode(errors="replace")
    assert b"ModuleNotFoundError" not in done.stderr
    assert b"No module named" not in done.stderr
