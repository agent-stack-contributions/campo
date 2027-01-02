"""Run inside the image source pinned by campo/check."""

import json
from pathlib import Path

from control_plane.host.config import load
from control_plane.host.storage.archives import run_profile
from control_plane.host.storage.policy import ArchiveRetention
from tests.conftest import REPO_ROOT, Hermetic
from tests.contracts.test_hermes_runs import source

__all__ = ["source"]


def test_hermes_archives(hermetic: Hermetic, source: Path) -> None:
    result = hermetic.run(
        [
            str(source / ".venv/bin/python"),
            "-I",
            "-B",
            str(Path(__file__).with_name("hermes_archive_probe.py")),
            str(source),
            str(REPO_ROOT / "control_plane/host/storage/archive_runtime.py"),
        ],
        env={"HERMES_HOME": str(hermetic.root / "archives")},
        timeout=90,
    )
    assert result.returncode == 0, result.stderr
    seen = json.loads(result.stdout.splitlines()[-1])
    assert seen["verified"] > 1
    assert seen["history_unchanged"]

    config = hermetic.root / "host.yml"
    example = (REPO_ROOT / "examples/host/connected-vm.yml").read_text()
    config.write_text(
        "state_dir: state\n"
        + example.replace("executable: hermes", f"executable: {hermetic.bin}/hermes")
    )
    home = hermetic.root / "archives"
    report = run_profile(
        load(config), home, ArchiveRetention(), apply=True, duplicates=True
    )
    assert not report["errors"], report
    assert report["duplicates"]["referenced_bytes"] >= len(b"duplicate")
    assert report["removed"]["files"] == 1
    assert not (home / "cache/pruned/orphan.txt").exists()
    for name in ("p1.json", "p2.json", "p3.json", "p4.json", "p5.json"):
        assert (home / "cache/pruned" / name).read_bytes() == b"duplicate"
