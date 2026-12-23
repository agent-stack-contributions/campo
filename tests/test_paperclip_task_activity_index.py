"""Check the Paperclip patch that indexes the newest activity of each task.

The patch carries upstream's database-backed test. It runs in the Paperclip source
tree, so this file only guards what Campo ships.
"""

import hashlib
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
IMAGE = ROOT / "components/orchestration/paperclip/image"
PATCH_NAME = "paperclip-task-activity-index.patch"
MIGRATION = "0337_task_activity_index"
# SHA-256 of upstream's 0414_closed_edwin_jarvis.sql, which adds the same index.
UPSTREAM_SHA256 = "dcdcb9562e4f6602776fd23245b6891014343d52604b25c003658ae364578f05"


def added_lines(file_path: str) -> str:
    patch = (IMAGE / PATCH_NAME).read_text(encoding="utf-8")
    section = patch.split(f"+++ b/{file_path}\n", 1)[1].split("diff --git ", 1)[0]
    return "\n".join(line[1:] for line in section.splitlines() if line.startswith("+"))


def test_patch_follows_the_migration_before_it() -> None:
    entries = [
        line.split()
        for line in (IMAGE / "series").read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.startswith("#")
    ]
    assert [PATCH_NAME, "reporting-line"] in entries
    names = [entry[0] for entry in entries]
    # Its journal entry follows the migration that this patch adds.
    assert names.index("paperclip-chat-agent-mentions.patch") < names.index(PATCH_NAME)


def test_migration_is_byte_identical_to_upstream() -> None:
    """Paperclip records applied migrations by hash.

    The same bytes let a later version count its own migration as applied.
    """
    sql = added_lines(f"packages/db/src/migrations/{MIGRATION}.sql")
    assert hashlib.sha256(sql.encode()).hexdigest() == UPSTREAM_SHA256


def test_migration_runs_outside_a_transaction_and_is_listed() -> None:
    """PostgreSQL refuses `CREATE INDEX CONCURRENTLY` inside a transaction."""
    assert f'"{MIGRATION}.sql"' in added_lines("packages/db/src/client.ts")
    journal = added_lines("packages/db/src/migrations/meta/_journal.json")
    entry = json.loads(journal[journal.index("{") :] + "}")
    assert (entry["idx"], entry["tag"]) == (337, MIGRATION)
