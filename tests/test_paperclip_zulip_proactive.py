"""Tests for the Paperclip Zulip finish and proactive topic initiation patch.

Extracts `server/src/services/zulip/proactive.ts` straight from the patch and
executes it under Node.js (via `stripTypeScriptTypes`) so GitHub quality and
qualification checks run the real validation, authorization, rate-limit,
reservation, and error-handling logic rather than matching patch text alone.
"""

from __future__ import annotations

import shutil
import subprocess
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


def test_proactive_module_executes_all_guards_under_node(tmp_path: Path) -> None:
    node = shutil.which("node")
    assert node, "node binary required on PATH"
    ts_path = tmp_path / "proactive.ts"
    ts_path.write_text(
        _added("server/src/services/zulip/proactive.ts"), encoding="utf-8"
    )
    probe = tmp_path / "probe.mjs"
    probe.write_text(
        """
import assert from "node:assert/strict";
import { readFileSync, writeFileSync } from "node:fs";
import { stripTypeScriptTypes } from "node:module";
import { pathToFileURL } from "node:url";

const js = stripTypeScriptTypes(readFileSync(process.argv[2], "utf8"), { mode: "strip" });
const modPath = process.argv[2].replace(/\\.ts$/, ".mjs");
writeFileSync(modPath, js);
const mod = await import(pathToFileURL(modPath).href);

// canFinishZulipSetup
assert.equal(mod.canFinishZulipSetup({ provider: "zulip", providerAccountId: "https://chat.test", setup: { testStartedAt: "2026-12-25T00:00:00Z" } }), true);
assert.equal(mod.canFinishZulipSetup({ provider: "zulip", providerAccountId: null, setup: { testStartedAt: "2026-12-25T00:00:00Z" } }), false);
assert.equal(mod.canFinishZulipSetup({ provider: "zulip", providerAccountId: "https://chat.test", setup: { testStartedAt: null } }), false);
assert.equal(mod.canFinishZulipSetup({ provider: "slack", providerAccountId: "T1", setup: { testStartedAt: "2026-12-25T00:00:00Z" } }), false);

// resolveProactiveRateLimit
assert.deepEqual(mod.resolveProactiveRateLimit(0, 900), { enabled: false, maxTopics: 0, windowSeconds: 900 });
assert.deepEqual(mod.resolveProactiveRateLimit(null, undefined), { enabled: true, maxTopics: 12, windowSeconds: 900 });
assert.deepEqual(mod.resolveProactiveRateLimit(3, 10), { enabled: true, maxTopics: 3, windowSeconds: 60 });

// isAgentInReportingLine (root, self, direct, transitive, unrelated, cycle)
const org = new Map([
  ["ceo", { id: "ceo", reportsTo: null }],
  ["lead", { id: "lead", reportsTo: "ceo" }],
  ["eng", { id: "eng", reportsTo: "lead" }],
  ["peer", { id: "peer", reportsTo: "ceo" }],
  ["cycA", { id: "cycA", reportsTo: "cycB" }],
  ["cycB", { id: "cycB", reportsTo: "cycA" }],
]);
assert.equal(mod.isAgentInReportingLine("ceo", "peer", org), true);
assert.equal(mod.isAgentInReportingLine("ceo", null, org), true);
assert.equal(mod.isAgentInReportingLine("lead", "lead", org), true);
assert.equal(mod.isAgentInReportingLine("lead", "eng", org), true);
assert.equal(mod.isAgentInReportingLine("lead", "peer", org), false);
assert.equal(mod.isAgentInReportingLine("cycA", "peer", org), false);

// Multiple managerless agents must not oversee each other's or unassigned issues.
const multiRootOrg = new Map([
  ["rootA", { id: "rootA", reportsTo: null }],
  ["reportA", { id: "reportA", reportsTo: "rootA" }],
  ["rootB", { id: "rootB", reportsTo: null }],
  ["reportB", { id: "reportB", reportsTo: "rootB" }],
]);
assert.equal(mod.isAgentInReportingLine("rootA", "rootA", multiRootOrg), true);
assert.equal(mod.isAgentInReportingLine("rootA", "reportA", multiRootOrg), true);
assert.equal(mod.isAgentInReportingLine("rootA", "rootB", multiRootOrg), false);
assert.equal(mod.isAgentInReportingLine("rootA", "reportB", multiRootOrg), false);
assert.equal(mod.isAgentInReportingLine("rootA", null, multiRootOrg), false);
assert.equal(mod.isAgentInReportingLine("rootB", null, multiRootOrg), false);

const ISSUE_ID = "11111111-1111-4111-8111-111111111111";
function baseDeps(overrides = {}) {
  const events = [];
  return {
    events,
    findActiveEndpoint: async () => ({
      id: "ep-1", companyId: "co-1", provider: "zulip", status: "active",
      providerAccountId: "https://chat.test", communicationInstructions: null,
      maxAgentHandoffs: 12, agentHandoffWindowSeconds: 900,
    }),
    findEnabledResources: async () => [
      { id: "res-1", providerResourceId: "6", label: "#website-studio", availability: "available", enabled: true },
    ],
    findIssue: async () => ({ id: ISSUE_ID, companyId: "co-1", status: "in_progress", assigneeAgentId: "eng", createdByAgentId: "lead" }),
    canPublishPublicly: async () => true,
    authorizeAgentIssue: async () => true,
    sanitizeBody: (text) => ({ text: `[safe] ${text}` }),
    reserveSlot: async () => { events.push("reserve"); return { conversationId: "conv-1", publicationId: "pub-1", idempotencyKey: "proactive:ep-1:1", createdConversation: true }; },
    postToZulip: async (_ep, _tid, text) => { events.push(`post:${text}`); return { id: "99" }; },
    markPublished: async () => { events.push("published"); },
    markFailed: async ({ createdConversation, errorMessage }) => { events.push(`failed:${createdConversation}:${errorMessage}`); },
    encodeThreadId: (streamId, topic) => `zulip:stream:${streamId}:${topic}`,
    ...overrides,
  };
}

const okInput = { stream: "#website-studio", topic: "Strategy critique", body: "Hello team", issueId: ISSUE_ID };

// Happy path: reserve happens before post, sanitized text is posted, marked published
{
  const deps = baseDeps();
  const res = await mod.startAgentZulipTopicWithDeps(deps, "co-1", "lead", okInput);
  assert.equal(res.messageId, "99");
  assert.equal(res.conversationId, "conv-1");
  assert.deepEqual(deps.events, ["reserve", "post:[safe] Hello team", "published"]);
}

// Disabled rate limit (0) blocks before reserve or post
{
  const deps = baseDeps({
    findActiveEndpoint: async () => ({
      id: "ep-1", companyId: "co-1", provider: "zulip", status: "active",
      providerAccountId: "https://chat.test", communicationInstructions: null,
      maxAgentHandoffs: 0, agentHandoffWindowSeconds: 900,
    }),
  });
  await assert.rejects(() => mod.startAgentZulipTopicWithDeps(deps, "co-1", "lead", okInput), (e) => e.status === 403);
  assert.deepEqual(deps.events, []);
}

// Closed issue, private issue, unauthorized agent, and disabled stream all fail closed before posting
for (const [label, overrides, expectedStatus] of [
  ["missing endpoint", { findActiveEndpoint: async () => null }, 409],
  ["disabled stream", { findEnabledResources: async () => [{ id: "res-1", providerResourceId: "6", label: "#website-studio", availability: "available", enabled: false }] }, 403],
  ["closed issue", { findIssue: async () => ({ id: ISSUE_ID, companyId: "co-1", status: "done", assigneeAgentId: "eng", createdByAgentId: "lead" }) }, 409],
  ["private issue", { canPublishPublicly: async () => false }, 403],
  ["unauthorized agent", { authorizeAgentIssue: async () => false }, 403],
  ["existing topic conflict", { reserveSlot: async () => { throw new mod.ProactiveTopicError(409, "different issue"); } }, 409],
  ["rate limit hit", { reserveSlot: async () => { throw new mod.ProactiveTopicError(429, "limit reached"); } }, 429],
]) {
  const deps = baseDeps(overrides);
  await assert.rejects(
    () => mod.startAgentZulipTopicWithDeps(deps, "co-1", "lead", okInput),
    (e) => e.status === expectedStatus,
    label,
  );
  assert.equal(deps.events.some((ev) => ev.startsWith("post:")), false, `${label} must not post`);
}

// Post failure on a newly created conversation marks failed with createdConversation=true
{
  const deps = baseDeps({
    postToZulip: async () => { throw new Error("zulip down"); },
  });
  await assert.rejects(() => mod.startAgentZulipTopicWithDeps(deps, "co-1", "lead", okInput), /zulip down/);
  assert.deepEqual(deps.events, ["reserve", "failed:true:zulip down"]);
}

// Null response on a newly created conversation also marks failed with createdConversation=true
{
  const deps = baseDeps({
    postToZulip: async () => null,
  });
  await assert.rejects(() => mod.startAgentZulipTopicWithDeps(deps, "co-1", "lead", okInput), (e) => e.status === 409);
  assert.deepEqual(deps.events, ["reserve", "failed:true:Zulip did not accept the opening topic message"]);
}

// Post failure on an existing conversation passes createdConversation=false so it is preserved
{
  const deps = baseDeps({
    postToZulip: async () => { throw new Error("timeout"); },
  });
  deps.reserveSlot = async () => { deps.events.push("reserve"); return { conversationId: "conv-existing", publicationId: "pub-2", idempotencyKey: "proactive:ep-1:2", createdConversation: false }; };
  await assert.rejects(() => mod.startAgentZulipTopicWithDeps(deps, "co-1", "lead", okInput), /timeout/);
  assert.deepEqual(deps.events, ["reserve", "failed:false:timeout"]);
}

// Input bounds validation
{
  const deps = baseDeps();
  await assert.rejects(() => mod.startAgentZulipTopicWithDeps(deps, "co-1", "lead", { ...okInput, topic: "x".repeat(61) }), (e) => e.status === 400);
  await assert.rejects(() => mod.startAgentZulipTopicWithDeps(deps, "co-1", "lead", { ...okInput, stream: "a\\nb" }), (e) => e.status === 400);
  await assert.rejects(() => mod.startAgentZulipTopicWithDeps(deps, "co-1", "lead", { ...okInput, issueId: "not-a-uuid" }), (e) => e.status === 400);
}
console.log("ALL_PROACTIVE_NODE_TESTS_OK");
""",
        encoding="utf-8",
    )
    proc = subprocess.run(  # noqa: S603 -- runs local probe against patched TypeScript
        [node, str(probe), str(ts_path)],
        capture_output=True,
        text=True,
        check=True,
        timeout=20,
    )
    assert "ALL_PROACTIVE_NODE_TESTS_OK" in proc.stdout


def test_routes_and_service_wire_proactive_and_finish_helpers() -> None:
    service = _added("server/src/services/chat-channels.ts")
    assert "if (!canFinishZulipSetup(endpoint))" in service
    assert "if (optionalSlackTest && !canFinishZulipSetup(endpoint))" in service
    assert "startAgentZulipTopicWithDeps(" in service
    assert "pg_advisory_xact_lock" in service
    assert 'inArray(chatPublications.state, ["pending", "published"])' in service
    assert "existing.issueId !== issue.id" in service
    assert 'existing.state !== "active"' in service
    assert "canActorReadIssuePrivacy(" in service
    assert "authorizationService(db).decide(" in service
    assert "isAgentInReportingLine(" in service
    assert 'ne(agents.status, "terminated")' in service
    assert "createdConversation" in service
    assert ".delete(chatConversations)" in service
    assert "sql`not (${chatPublications.idempotencyKey} like 'proactive:%')`" in service
    assert "publicationEligibility" in service

    routes = _added("server/src/routes/chat-channels.ts")
    assert '"/agents/me/chat/topics"' in routes
    assert "validate(startAgentChatTopicSchema)" in routes
    assert 'req.actor.type !== "agent"' in routes
    assert "ZULIP_MAX_TOPIC_CHARS" in routes
