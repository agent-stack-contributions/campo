"""Sandbox entry points must load without the CLI priming the import cache."""

import subprocess
import sys
from pathlib import Path

import pytest


@pytest.mark.parametrize("module", ["health", "testenv_network"])
def test_standalone_import(module: str) -> None:
    subprocess.run(  # noqa: S603 - fixed module names from the parameter list
        [sys.executable, "-c", f"import control_plane.sandbox.{module}"],
        cwd=Path(__file__).resolve().parents[1],
        check=True,
    )
