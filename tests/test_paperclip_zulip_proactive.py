"""Checks for the Paperclip Zulip finish and proactive topic initiation patch."""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
IMAGE = ROOT / "components/orchestration/paperclip/image"
PATCH_NAME = "paperclip-zulip-proactive-and-finish.patch"


def _added(file_path: str) -> str:
    patch = (IMAGE / PATCH_NAME).read_text(encoding="utf-8")
    section = patch.split(f"+++ b/{file_path}\n", 1)[1].split("diff --git ", 1)[0]
    return "\n".join(line[1:] for line in section.splitlines() if line.startswith("+"))


def test_patch_follows_zulip_and_agent_mention_patches() -> None:
    entries = [
        line.split()
        for line in (IMAGE / "series").read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.startswith("#")
    ]
    names = [entry[0] for entry in entries]
    for earlier in (
        "paperclip-zulip-chat-channel.patch",
        "paperclip-chat-agent-mentions.patch",
    ):
        assert names.index(earlier) < names.index(PATCH_NAME)
    assert [PATCH_NAME, "reporting-line"] in entries


def test_zulip_finish_requires_verified_provider_account_and_setup_step() -> None:
    service = _added("server/src/services/chat-channels.ts")
    assert 'endpoint.provider === "zulip"' in service
    assert "Boolean(endpoint.providerAccountId)" in service
    assert "Boolean(endpoint.setup.testStartedAt)" in service
    assert "allowUnlinkedPeople" not in service.replace(
        "because `allowUnlinkedPeople` stays false.", ""
    )


def test_proactive_topic_enforces_scope_rate_limit_sanitization_and_audit() -> None:
    service = _added("server/src/services/chat-channels.ts")
    assert "async function startAgentZulipTopic(" in service
    assert "eq(chatEndpoints.assignedAgentId, agentId)" in service
    assert 'eq(chatEndpoints.status, "active")' in service
    assert "eq(chatEndpointResources.enabled, true)" in service
    assert "eq(issues.companyId, companyId)" in service
    assert 'like(chatPublications.idempotencyKey, "proactive:%")' in service
    assert "throw tooManyRequests(" in service
    assert 'source: "agent_comment"' in service
    assert "projectSafeChatPublication(" in service
    assert "thread(threadId).post(safePayload.text)" in service
    assert "idempotencyKey: `proactive:${endpoint.id}:${sent.id}`" in service


def test_proactive_topic_route_requires_authenticated_agent_actor() -> None:
    routes = _added("server/src/routes/chat-channels.ts")
    assert '"/agents/me/chat/topics"' in routes
    assert "validate(startAgentChatTopicSchema)" in routes
    assert 'req.actor.type !== "agent"' in routes
    assert "!req.actor.agentId || !req.actor.companyId" in routes
    assert "res.status(201).json(result)" in routes
