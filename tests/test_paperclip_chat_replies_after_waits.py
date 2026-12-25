"""Check the Paperclip patch that answers in the chat after a task had to wait.

The patch carries its own database-backed tests, which run real turns with a simulated
agent in the Paperclip source tree. This file only guards what Campo ships.
"""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
IMAGE = ROOT / "components/orchestration/paperclip/image"
PATCH_NAME = "paperclip-chat-replies-after-waits.patch"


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
        "paperclip-chat-child-completion-origin.patch",
        "paperclip-monitor-blocked-dependency-recovery.patch",
    ):
        assert names.index(earlier) < names.index(PATCH_NAME)
    assert [PATCH_NAME, "reporting-line"] in entries


def test_every_resolved_blocker_wake_can_reach_the_chat() -> None:
    summary = added_lines("server/src/services/heartbeat-run-summary.ts")
    for source in (
        "issue.blockers_resolved",
        "issue.blockers_restored",
        "workspace.finalize",
        "issue_graph_liveness.backstop",
    ):
        assert f'"{source}"' in summary


def test_native_runtime_names_the_blocker_in_the_context() -> None:
    sender = added_lines(
        "server/src/services/native-runtime/status-decision-committer.ts"
    )
    assert "resolvedBlockerIssueId: input.issueId," in sender


def test_merging_uses_the_same_sender_list() -> None:
    merge = added_lines("server/src/services/heartbeat/run-preparation.ts")
    assert "isBlockersResolvedWakeContext(incoming)" in merge


def test_reply_needs_the_server_record_and_no_board_comment() -> None:
    issues = added_lines("server/src/services/issues.ts")
    assert "if (!blockerWake) return emptyChatResolution();" in issues
    assert 'eq(agentWakeupRequests.source, "automation")' in issues
    # Both paths use the check: a finished subtask and a resolved blocker.
    assert issues.count("await mergedCommentsCameFromChat(") == 2


def test_patch_ships_its_database_tests() -> None:
    tests = added_lines("server/src/__tests__/heartbeat-chat-followup.test.ts")
    for name in (
        "sends the reply of the recovery wake from %s to the chat, once",
        "sends the reply of the native runtime's wake to the chat, once",
        "answers once when both wakes arrive during the parent's turn",
        "starts no second turn when the parent is already %s",
        "keeps the answer to a merged Board comment out of the chat",
        "publishes nothing when a Board comment joins a %s that comes %s",
    ):
        assert name in tests
