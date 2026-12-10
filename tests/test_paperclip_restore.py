"""Check that restore refuses bad archives and occupied Compose projects."""

import hashlib
import os
import subprocess
from pathlib import Path

import pytest

RESTORE = (
    Path(__file__).resolve().parents[1]
    / "components/orchestration/paperclip/backup/restore.sh"
)


@pytest.mark.parametrize(
    ("invalid_backup", "expected"),
    [
        (True, "checksum"),
        (False, "Restore requires a fresh Compose project"),
    ],
)
def test_restore_refuses_before_starting_a_database(tmp_path, invalid_backup, expected):
    archive = tmp_path / "database.dump"
    archive.write_bytes(b"synthetic database archive")
    checksum = hashlib.sha256(b"bad" if invalid_backup else archive.read_bytes())
    (tmp_path / "SHA256SUMS").write_text(f"{checksum.hexdigest()}  database.dump\n")
    docker = tmp_path / "docker"
    docker.write_text(
        "#!/bin/sh\n"
        'case "$*" in\n'
        "  'compose ps -a -q') echo existing-container;;\n"
        "  'volume ls '*) :;;\n"
        '  *) touch "$TRACE"; exit 99;;\n'
        "esac\n"
    )
    docker.chmod(0o700)
    trace = tmp_path / "mutation"
    proc = subprocess.run(  # noqa: S603 -- checked-in source and synthetic inputs
        ["sh", str(RESTORE), str(tmp_path)],  # noqa: S607 -- fixed shell executable
        env={
            **os.environ,
            "PATH": f"{tmp_path}:{os.environ['PATH']}",
            "COMPOSE_PROJECT_NAME": "synthetic-restore",
            "TRACE": str(trace),
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 1
    assert expected in proc.stderr or expected in proc.stdout
    assert not trace.exists()
