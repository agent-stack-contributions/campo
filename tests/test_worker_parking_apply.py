"""Apply the worker parking patch to a clean pinned Paperclip source tree."""

import os
import shutil
import subprocess
import tarfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
IMAGE = ROOT / "components/orchestration/paperclip/image"
DEFAULT_TARBALL = Path(
    "/opt/knowledge/references/"
    "paperclip-1b4c803816e82b0265c8422e1a804327a7ed8c54.tar.gz"
)
PARKED_FILES = (
    "packages/adapters/hermes/src/gateway/server/execute.ts",
    "packages/adapters/hermes/src/gateway/server/worker-parking.ts",
    "server/src/modules/agent-lifecycle/index.ts",
    "server/src/services/hermes-capacity.ts",
    "server/src/services/hermes-worker-parking.ts",
)


@pytest.mark.parametrize("variant", ["managed", "reporting-line"])
def test_worker_parking_patch_applies_to_pinned_source(tmp_path, variant):
    tarball = Path(os.environ.get("PAPERCLIP_SOURCE_TARBALL", DEFAULT_TARBALL))
    if not tarball.is_file():
        pytest.skip(f"pinned Paperclip source tarball not available: {tarball}")
    with tarfile.open(tarball) as archive:
        archive.extractall(tmp_path, filter="data")
    source = tmp_path / "paperclip-1b4c8038"
    git = shutil.which("git")
    assert git, "git binary required on PATH"
    assert (source / "packages/adapters/hermes/src/gateway/server/execute.ts").is_file()

    entries = [
        line.split()
        for line in (IMAGE / "series").read_text().splitlines()
        if line.strip() and not line.startswith("#")
    ]
    applied = []
    for patch, *variants in entries:
        if variant not in variants:
            continue
        result = subprocess.run(  # noqa: S603 -- fixed local patch list
            [git, "apply", str(IMAGE / patch)],
            cwd=source,
            capture_output=True,
            text=True,
            check=False,
        )
        assert result.returncode == 0, f"{patch}: {result.stderr}"
        applied.append(patch)
    assert applied[-1] == "paperclip-worker-parking.patch"
    for relative in PARKED_FILES:
        assert (source / relative).is_file(), relative
    assert (
        "beginHermesWorkerDispatch"
        in (
            source / "packages/adapters/hermes/src/gateway/server/worker-parking.ts"
        ).read_text()
    )
    assert (
        "sweepHermesWorkerParking"
        in (source / "server/src/services/hermes-worker-parking.ts").read_text()
    )
    assert (
        "workerParkingPort"
        in (
            source / "packages/adapters/hermes/src/gateway/server/execute.ts"
        ).read_text()
    )
