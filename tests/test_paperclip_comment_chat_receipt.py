"""Check the Paperclip patch that shows agents whether their own reports arrived.

The patch carries its own database-backed tests. They run in the Paperclip source tree,
so this file only guards what Campo ships and what it tells agents.
"""

from pathlib import Path

from control_plane.host.practices import PAPERCLIP_SKILL_MD

ROOT = Path(__file__).resolve().parents[1]
IMAGE = ROOT / "components/orchestration/paperclip/image"
PATCH_NAME = "paperclip-comment-chat-receipt.patch"
STATUSES = ("delivered", "pending", "awaiting_consent", "unknown", "failed")


def added_lines(file_path: str) -> str:
    patch = (IMAGE / PATCH_NAME).read_text(encoding="utf-8")
    section = patch.split(f"+++ b/{file_path}\n", 1)[1].split("diff --git ", 1)[0]
    return "\n".join(line[1:] for line in section.splitlines() if line.startswith("+"))


def test_patch_ships_in_the_reporting_line_image() -> None:
    series = (IMAGE / "series").read_text(encoding="utf-8").splitlines()
    assert f"{PATCH_NAME} reporting-line" in series


def test_only_the_author_gets_the_receipt() -> None:
    service = added_lines("server/src/services/comment-chat-delivery.ts")
    assert "comment.authorAgentId === agentId" in service
    assert "eq(chatPublications.companyId, companyId)" in service
    # Provider errors are for the board.
    assert "redactedError" not in service
    routes = added_lines("server/src/routes/issues.ts")
    assert routes.count('req.actor.type === "agent" ? req.actor.agentId : null') == 2


def test_patch_ships_its_database_tests() -> None:
    tests = added_lines("server/src/__tests__/comment-chat-delivery.test.ts")
    assert "keeps the receipt from every other reader" in tests
    assert "gives the native runner's task history the same receipt" in tests


def test_agents_learn_what_each_status_means() -> None:
    service = added_lines("server/src/services/comment-chat-delivery.ts")
    lead = (ROOT / "control_plane/sandbox/team-lead.md").read_text(encoding="utf-8")
    assert "chatDelivery" in lead
    for status in STATUSES:
        assert f'"{status}"' in service
        assert f"`{status}`" in PAPERCLIP_SKILL_MD
        assert f"`{status}`" in lead
