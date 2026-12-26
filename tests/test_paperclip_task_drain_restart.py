"""Check the Paperclip patch that keeps a task drain across a restart.

The patch carries its own database-backed tests. They run in the Paperclip source tree,
so this file only guards what Campo ships.
"""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
IMAGE = ROOT / "components/orchestration/paperclip/image"
PATCH_NAME = "paperclip-task-drain-survives-restart.patch"


def added_lines(file_path: str) -> str:
    patch = (IMAGE / PATCH_NAME).read_text(encoding="utf-8")
    section = patch.split(f"+++ b/{file_path}\n", 1)[1].split("diff --git ", 1)[0]
    return "\n".join(line[1:] for line in section.splitlines() if line.startswith("+"))


def test_reporting_line_image_uses_the_patch() -> None:
    entries = (IMAGE / "series").read_text(encoding="utf-8").splitlines()
    assert f"{PATCH_NAME} reporting-line" in entries


def test_startup_restores_the_drain_and_recovers_when_it_ends() -> None:
    startup = added_lines("server/src/index.ts")
    assert "await restoreSavedTaskDrain(db as any);" in startup
    assert "onTaskDrainEnded(() => {" in startup
    # Startup recovery must not fail runs that this process started itself.
    assert "reapOrphanedRuns({ startedBefore: processStartedAt })" in startup
    recovery = added_lines("server/src/services/heartbeat/recovery.ts")
    assert "activeRunIds: activeRunExecutions," in recovery


def test_drain_is_saved_and_cleared_with_its_audit_record() -> None:
    routes = added_lines("server/src/routes/instance-settings.ts")
    assert "return saveTaskDrain(tx as unknown as Db, computed);" in routes
    assert "await clearSavedTaskDrain(tx as unknown as Db);" in routes


def test_status_says_whether_the_drain_survives_a_restart() -> None:
    # The host must not claim a hold on an image that cannot keep one.
    status = added_lines("server/src/services/heartbeat.ts")
    assert "saved: state?.saved === true," in status


def test_patch_ships_its_database_tests() -> None:
    tests = added_lines("server/src/__tests__/heartbeat-task-drain-restart.test.ts")
    for name in (
        "starts no run after a restart while held",
        "drops a drain that expired while the server was down",
        "ends a restored drain at its original end time",
        "keeps a drain without an end time",
        "keeps holding when the saved drain cannot be read",
        '["null", null]',
        "recovers runs the old process left behind once the drain ends",
        "does not claim a native run that this process is already executing",
    ):
        assert name in tests
