"""Keep every negative case outside the real source tree and Git index."""

from pathlib import Path

import pytest

from .support import Workspace, copy_workspace


@pytest.fixture
def workspace(tmp_path: Path, request: pytest.FixtureRequest) -> Workspace:
    return copy_workspace(tmp_path / "source", request)
