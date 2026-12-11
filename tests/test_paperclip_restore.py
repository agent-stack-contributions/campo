"""Check that restore refuses bad archives and occupied Compose projects."""

import hashlib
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
def test_restore_refuses_before_starting_a_database(
    tmp_path, hermetic, invalid_backup, expected
):
    archive = tmp_path / "database.dump"
    archive.write_bytes(b"synthetic database archive")
    checksum = hashlib.sha256(b"bad" if invalid_backup else archive.read_bytes())
    (tmp_path / "SHA256SUMS").write_text(f"{checksum.hexdigest()}  database.dump\n")
    # The engine is a stub: the script must reach this one, never a host `docker`.
    hermetic.tool(
        "docker",
        'case "$*" in\n'
        "  'compose ps -a -q') echo existing-container;;\n"
        "  'volume ls '*) :;;\n"
        "  *) exit 99;;\n"
        "esac",
    )
    proc = hermetic.run(
        ["/bin/sh", str(RESTORE), str(tmp_path)],
        env={"COMPOSE_PROJECT_NAME": "synthetic-restore"},
    )
    assert proc.returncode == 1
    assert expected in proc.stderr or expected in proc.stdout
    if invalid_backup:
        # A rejected archive never reaches the engine.
        assert hermetic.invoked("docker") == []
    else:
        assert hermetic.invoked("docker") == [
            "compose ps -a -q",
            "volume ls -q --filter label=com.docker.compose.project=synthetic-restore",
        ]
