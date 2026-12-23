"""Check the Paperclip patch that lets wake-ups on blocked tasks start.

The patch carries its own database-backed tests. They run in the Paperclip source tree,
so this file only guards what Campo ships.
"""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
IMAGE = ROOT / "components/orchestration/paperclip/image"
PATCH_NAME = "paperclip-blocked-wake-dispatch.patch"


def added_lines(file_path: str) -> str:
    patch = (IMAGE / PATCH_NAME).read_text(encoding="utf-8")
    section = patch.split(f"+++ b/{file_path}\n", 1)[1].split("diff --git ", 1)[0]
    return "\n".join(line[1:] for line in section.splitlines() if line.startswith("+"))


def test_patch_follows_the_patches_it_changes() -> None:
    entries = [
        line.split()
        for line in (IMAGE / "series").read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.startswith("#")
    ]
    names = [entry[0] for entry in entries]
    for earlier in (
        "paperclip-blocked-child-escalation.patch",
        "paperclip-monitor-blocked-dependency-recovery.patch",
    ):
        assert names.index(earlier) < names.index(PATCH_NAME)
    assert [PATCH_NAME, "reporting-line"] in entries


def test_unblock_request_needs_the_named_owner_and_the_server_record() -> None:
    dispatch = added_lines("server/src/modules/run-dispatch/adapters/postgres.ts")
    assert 'issue?.status === "blocked"' in dispatch
    assert "unblockOwnerAgentId(issue) === input.agentId" in dispatch
    assert (
        "unblockRequestIdempotencyKey(issue.id, issue.blockedTransitionAt)" in dispatch
    )
    assert 'eq(agentWakeupRequests.source, "automation")' in dispatch


def test_chat_retry_needs_the_exact_messages() -> None:
    queue = added_lines("server/src/services/heartbeat/queue.ts")
    assert 'eq(chatActions.kind, "failed_run_retry")' in queue
    assert "->'commentIds' ? ${commentId}" in queue


def test_patch_ships_its_database_tests() -> None:
    unblock = added_lines("server/src/__tests__/unblock-request-dispatch.test.ts")
    assert "starts the named owner although another agent is assigned" in unblock
    assert "still cancels a request that no longer applies" in unblock
    retry = added_lines("server/src/__tests__/durable-chat-wakeup.test.ts")
    assert "starts an authorized retry on a dependency-blocked task" in retry
