"""Executable Wave 1 tests for Paperclip privacy suppression and streaming redaction."""

from __future__ import annotations

from pathlib import Path

from tests.test_wave1_paperclip_reliability import extract_added_file, run_node

IMAGE = Path(__file__).resolve().parents[1] / "components/orchestration/paperclip/image"


def test_privacy_suppression_and_placeholder_clearing_executed_in_node() -> None:
    privacy_ts = extract_added_file(
        "paperclip-privacy-suppression-placeholder-clear.patch",
        "server/src/services/chat-privacy-suppression.ts",
    )
    script = """
const p = await import(urls["privacy.ts"]);
const calls = [];
const cleared = [];

const res = await p.clearPublicPlaceholderMessages({
  targets: [
    { providerMessageId: "m-del", publicationIds: ["pub-1"] },
    { providerMessageId: "m-gone", publicationIds: ["pub-2"] },
    { providerMessageId: "m-edit", publicationIds: ["pub-3"] },
    { providerMessageId: "m-fail", publicationIds: ["pub-4"] },
  ],
  canDelete: true,
  canEdit: true,
  deleteMessage: async (id) => {
    calls.push(`delete:${id}`);
    if (id === "m-gone") throw new Error("Invalid message(s)");
    if (id === "m-edit" || id === "m-fail") throw new Error("permission denied");
  },
  editMessage: async (id, markdown) => {
    calls.push(`edit:${id}:${markdown}`);
    if (id === "m-fail") throw new Error("edit denied");
  },
  isAlreadyDeleted: (err) => String(err.message).includes("Invalid message(s)"),
  markCleared: async (pubId) => { cleared.push(pubId); },
});

return {
  suppressPublicPrivate: p.isPublicChannelPrivateIssue({ issueVisibility: "private", isDirectMessage: false }),
  allowDmPrivate: p.isPublicChannelPrivateIssue({ issueVisibility: "private", isDirectMessage: true }),
  allowPublicNormal: p.isPublicChannelPrivateIssue({ issueVisibility: "public", isDirectMessage: false }),
  neutral: p.NEUTRAL_PRIVATE_PLACEHOLDER_MARKDOWN,
  calls,
  cleared,
  res,
};
"""
    out = run_node(script, {"privacy.ts": privacy_ts})
    assert out["suppressPublicPrivate"] is True
    assert out["allowDmPrivate"] is False
    assert out["allowPublicNormal"] is False
    assert out["neutral"] == "—"
    assert out["cleared"] == ["pub-1", "pub-2", "pub-3"]
    assert out["calls"] == [
        "delete:m-del",
        "delete:m-gone",
        "delete:m-edit",
        "edit:m-edit:—",
        "delete:m-fail",
        "edit:m-fail:—",
    ]
    assert out["res"]["methods"] == [
        {"providerMessageId": "m-del", "method": "deleted"},
        {"providerMessageId": "m-gone", "method": "already_deleted"},
        {"providerMessageId": "m-edit", "method": "edited"},
        {"providerMessageId": "m-fail", "method": "failed"},
    ]


def test_privacy_patch_avoids_pr283_duplicates_and_schedules_cleanup() -> None:
    patch = (IMAGE / "paperclip-privacy-suppression-placeholder-clear.patch").read_text(
        encoding="utf-8"
    )
    assert "server/src/services/zulip/adapter.ts" not in patch
    assert "server/src/services/zulip/client.ts" not in patch
    assert "messageDeletes: true" not in patch
    assert "clearPrivateIssuePublicPlaceholders(limit)" in patch
    assert 'eq(chatEndpoints.status, "active")' in patch
    assert "placeholderClearNextAttemptAt" in patch
    assert "orderBy(desc(chatPublications.updatedAt))" in patch
    assert "await notifyChatPublicationWork(tx);" in patch
    assert 'action: "chat.publication_suppressed_private"' in patch


def test_placeholder_cleanup_selection_and_backoff_in_node() -> None:
    privacy_ts = extract_added_file(
        "paperclip-privacy-suppression-placeholder-clear.patch",
        "server/src/services/chat-privacy-suppression.ts",
    )
    script = """
const p = await import(urls["privacy.ts"]);
const nowMs = Date.parse("2026-12-26T12:00:00Z");
const failed = [];
await p.clearPublicPlaceholderMessages({
  targets: [{ providerMessageId: "m-fail", publicationIds: ["pub-fail"] }],
  canDelete: true,
  canEdit: true,
  deleteMessage: async () => { throw new Error("boom"); },
  editMessage: async () => { throw new Error("boom"); },
  isAlreadyDeleted: () => false,
  markCleared: async () => {},
  onClearFailed: async (id) => { failed.push(id); },
});
const selected = p.selectPlaceholderCleanupTargets(
  [
    { endpointId: "e-inactive", endpointStatus: "paused", conversationId: "c1", issueId: "i1", updatedAt: "2026-12-26T12:00:00Z" },
    { endpointId: "e-backoff", endpointStatus: "active", conversationId: "c2", issueId: "i2", updatedAt: "2026-12-26T11:59:00Z", nextAttemptAt: "2026-12-26T12:05:00Z" },
    { endpointId: "e-old", endpointStatus: "active", conversationId: "c3", issueId: "i3", updatedAt: "2026-12-26T11:00:00Z" },
    { endpointId: "e-new", endpointStatus: "active", conversationId: "c4", issueId: "i4", updatedAt: "2026-12-26T11:50:00Z" },
    { endpointId: "e-new", endpointStatus: "active", conversationId: "c4", issueId: "i4", updatedAt: "2026-12-26T11:49:00Z" },
  ],
  nowMs,
  2,
);
return { failed, selectedIds: selected.map((x) => x.issueId) };
"""
    out = run_node(script, {"privacy.ts": privacy_ts})
    assert out["failed"] == ["pub-fail"]
    assert out["selectedIds"] == ["i4", "i3"]


def test_streaming_secret_redactor_pem_partial_footer_and_long_line_tail() -> None:
    helpers_ts = extract_added_file(
        "paperclip-secret-redaction-boundaries.patch",
        "server/src/secret-redaction-helpers.ts",
    )
    script = """
const h = await import(urls["helpers.ts"]);
const redactWithReport = (input) => {
  const categories = new Set();
  const text = h.applyExtraSecretPatterns(input, categories);
  return { text, categories: [...categories] };
};

// 1. Split PEM private key where chunk 1 ends inside the END footer (no trailing newline).
const eventsPem = [];
const pemRedactor = h.createStreamingSecretRedactorWithFn(redactWithReport, {
  maxHoldChars: 64,
  onRedact: (cats, stream) => eventsPem.push({ cats, stream }),
});
const pemBody = "MIIEvgIBADANBgkqhkiG9w0BAQEFAASCBK";
const pemHeader = "-----BEGIN " + "RSA PRIVATE KEY-----";
const c1 = pemRedactor.chunk("stdout", `before\\n${pemHeader}\\n${pemBody}\\n-----END RSA PRI`);
const c2 = pemRedactor.chunk("stdout", "VATE KEY-----\\nafter\\n");
const c3 = pemRedactor.finish("stdout");
const pemAll = c1 + c2 + c3;

// 2. Post-newline tail longer than maxHoldChars must keep trailing maxHoldChars buffered.
const eventsLong = [];
const longRedactor = h.createStreamingSecretRedactorWithFn(redactWithReport, {
  maxHoldChars: 32,
  onRedact: (cats, stream) => eventsLong.push({ cats, stream }),
});
const prefix = "a".repeat(80) + ";";
const l1 = longRedactor.chunk("stdout", `header\\n${prefix}AccountKey=PART1`);
const l2 = longRedactor.chunk("stdout", "PART2==;ok\\n");
const l3 = longRedactor.finish("stdout");
const longAll = l1 + l2 + l3;

// 3. YAML < 12 chars stays intact; >= 12 chars redacted; env short secret redacted.
const yamlShort = h.applyExtraSecretPatterns("password: required\\ntoken: expired", new Set());
const yamlLong = h.applyExtraSecretPatterns("api_key: supersecretvalue123", new Set());
const envShort = h.applyExtraSecretPatterns("API_KEY=shortpw", new Set());
const envPlaceholder = h.applyExtraSecretPatterns("API_KEY=changeme", new Set());
const dbUri = h.applyExtraSecretPatterns("postgres://appuser:MyDbPass!99@db.local/app", new Set());

return {
  c1,
  pemAll,
  pemBodyLeaked: c1.includes(pemBody) || pemAll.includes(pemBody),
  eventsPem,
  l1,
  longAll,
  part1Leaked: l1.includes("PART1") || longAll.includes("PART1") || longAll.includes("PART2"),
  eventsLong,
  yamlShort,
  yamlLong,
  envShort,
  envPlaceholder,
  dbUri,
  yamlMin: h.YAML_SECRET_MIN_LENGTH,
  pemMax: h.STREAM_PEM_MAX_HOLDBACK_CHARS,
};
"""
    out = run_node(script, {"helpers.ts": helpers_ts})
    # Chunk 1 must NOT flush the PEM body while the END footer is incomplete.
    assert out["pemBodyLeaked"] is False
    assert out["c1"] == "before\n"
    assert "***REDACTED***" in out["pemAll"]
    assert "after\n" in out["pemAll"]
    assert out["eventsPem"] == [{"cats": ["private_key"], "stream": "stdout"}]

    # Long post-newline line must retain its trailing holdback so split AccountKey is redacted.
    assert out["part1Leaked"] is False
    assert "AccountKey=***REDACTED***;ok" in out["longAll"]
    assert out["eventsLong"] == [{"cats": ["connection_string"], "stream": "stdout"}]

    assert out["yamlShort"] == "password: required\ntoken: expired"
    assert out["yamlLong"] == "api_key: ***REDACTED***"
    assert out["envShort"] == "API_KEY=***REDACTED***"
    assert out["envPlaceholder"] == "API_KEY=changeme"
    assert out["dbUri"] == "postgres://appuser:***REDACTED***@db.local/app"
    assert out["yamlMin"] == 12
    assert out["pemMax"] == 16_384


def test_secret_redaction_rationale_comments_present() -> None:
    patch = (IMAGE / "paperclip-secret-redaction-boundaries.patch").read_text(
        encoding="utf-8"
    )
    assert "paperclip-managed.Dockerfile" in patch
    assert "packages/adapter-utils" in patch
    assert "12 chars" in patch or ">=12 chars" in patch
    assert "16 KiB" in patch
    assert "createRunSecretAuditAggregator" in patch
    assert "createRunSecretAuditFlusher" in patch
    assert "flushSecretRedactionAudit" in patch


def test_placeholder_runtime_failure_backoff_and_missing_message_id_in_node() -> None:
    privacy_ts = extract_added_file(
        "paperclip-privacy-suppression-placeholder-clear.patch",
        "server/src/services/chat-privacy-suppression.ts",
    )
    script = """
const p = await import(urls["privacy.ts"]);
const cleared = [];
const backedOff = [];
await p.executePlaceholderCleanupWithRuntime({
  rows: [
    { id: "pub-missing", publicationMessageId: null, linkMessageId: null },
    { id: "pub-real", publicationMessageId: "msg-1", linkMessageId: null },
  ],
  resolveThread: async () => { throw new Error("runtime down"); },
  canDelete: true,
  canEdit: true,
  isAlreadyDeleted: () => false,
  markCleared: async (id) => { cleared.push(id); },
  onClearFailed: async (id) => { backedOff.push(id); },
});
return { cleared, backedOff };
"""
    out = run_node(script, {"privacy.ts": privacy_ts})
    assert out["cleared"] == ["pub-missing"]
    assert out["backedOff"] == ["pub-real"]


def test_placeholder_shared_provider_message_id_updates_all_publications_in_node() -> (
    None
):
    privacy_ts = extract_added_file(
        "paperclip-privacy-suppression-placeholder-clear.patch",
        "server/src/services/chat-privacy-suppression.ts",
    )
    script = """
const p = await import(urls["privacy.ts"]);
const deleteCalls = [];
const clearedOk = [];
const failedEdit = [];
const failedThread = [];
const rows = [
  { id: "pub-a", publicationMessageId: "msg-shared", linkMessageId: null },
  { id: "pub-b", publicationMessageId: "msg-shared", linkMessageId: null },
  { id: "pub-c", publicationMessageId: null, linkMessageId: "msg-shared" },
];
const part = p.partitionProgressPlaceholderRows(rows, "msg-shared");
await p.executePlaceholderCleanupWithRuntime({
  rows,
  resolveThread: async () => ({
    id: "t1",
    adapter: {
      deleteMessage: async (_t, id) => { deleteCalls.push(id); },
      editMessage: async () => {},
    },
  }),
  canDelete: true,
  canEdit: true,
  isAlreadyDeleted: () => false,
  markCleared: async (id) => { clearedOk.push(id); },
  onClearFailed: async (id) => { failedEdit.push(id); },
});
await p.executePlaceholderCleanupWithRuntime({
  rows,
  resolveThread: async () => null,
  canDelete: true,
  canEdit: true,
  isAlreadyDeleted: () => false,
  markCleared: async () => {},
  onClearFailed: async (id) => { failedThread.push(id); },
});
return { part, deleteCalls, clearedOk, failedEdit, failedThread };
"""
    out = run_node(script, {"privacy.ts": privacy_ts})
    assert out["part"]["targets"] == [
        {
            "providerMessageId": "msg-shared",
            "publicationIds": ["pub-a", "pub-b", "pub-c"],
        }
    ]
    assert out["deleteCalls"] == ["msg-shared"]
    assert out["clearedOk"] == ["pub-a", "pub-b", "pub-c"]
    assert out["failedEdit"] == []
    assert out["failedThread"] == ["pub-a", "pub-b", "pub-c"]


def test_secret_redaction_password_only_redis_and_quoted_spaces_in_node() -> None:
    helpers_ts = extract_added_file(
        "paperclip-secret-redaction-boundaries.patch",
        "server/src/secret-redaction-helpers.ts",
    )
    script = """
const h = await import(urls["helpers.ts"]);
return {
  redisPwOnly: h.applyExtraSecretPatterns("redis://:S3cr3tPass@cache.internal:6379/0", new Set()),
  redissPwOnly: h.applyExtraSecretPatterns("rediss://:MyRedisPass123!@redis.local:6380", new Set()),
  redisPlaceholder: h.applyExtraSecretPatterns("redis://:${REDIS_PASS}@cache.internal:6379/0", new Set()),
  yamlDqSpace: h.applyExtraSecretPatterns('client_secret: "multi word secret value"', new Set()),
  yamlSqSpace: h.applyExtraSecretPatterns("api_key: 'multi word key value'", new Set()),
  yamlShortQuoted: h.applyExtraSecretPatterns('password: "is required"', new Set()),
  yamlPlaceholderQuoted: h.applyExtraSecretPatterns('password: "<your password here>"', new Set()),
  envDqSpace: h.applyExtraSecretPatterns('API_KEY="my multi word key"', new Set()),
  envSqSpace: h.applyExtraSecretPatterns("PASSWORD='my multi word pass'", new Set()),
  envPlaceholderQuoted: h.applyExtraSecretPatterns('API_KEY="placeholder"', new Set()),
};
"""
    out = run_node(script, {"helpers.ts": helpers_ts})
    assert out["redisPwOnly"] == "redis://:***REDACTED***@cache.internal:6379/0"
    assert out["redissPwOnly"] == "rediss://:***REDACTED***@redis.local:6380"
    assert out["redisPlaceholder"] == "redis://:${REDIS_PASS}@cache.internal:6379/0"
    assert out["yamlDqSpace"] == 'client_secret: "***REDACTED***"'
    assert out["yamlSqSpace"] == "api_key: '***REDACTED***'"
    assert out["yamlShortQuoted"] == 'password: "is required"'
    assert out["yamlPlaceholderQuoted"] == 'password: "<your password here>"'
    assert out["envDqSpace"] == 'API_KEY="***REDACTED***"'
    assert out["envSqSpace"] == "PASSWORD='***REDACTED***'"
    assert out["envPlaceholderQuoted"] == 'API_KEY="placeholder"'


def test_audit_flusher_memoizes_in_flight_promise_in_node() -> None:
    helpers_ts = extract_added_file(
        "paperclip-secret-redaction-boundaries.patch",
        "server/src/secret-redaction-helpers.ts",
    )
    script = """
const h = await import(urls["helpers.ts"]);
const agg = h.createRunSecretAuditAggregator();
agg.record(["api_key"], "run_log:stdout");
let calls = 0;
let completed = false;
let resolveWrite;
const writePromise = new Promise((res) => { resolveWrite = res; });
const flush = h.createRunSecretAuditFlusher(agg, async () => {
  calls += 1;
  await writePromise;
  completed = true;
});
// First call fires without awaiting (simulating identityRedactor.finish).
const p1 = flush();
// Second call awaits flush (simulating finally block).
const p2 = flush();
const beforeResolve = completed;
resolveWrite();
await p2;
await p1;
return { calls, beforeResolve, afterAwait: completed, samePromise: p1 === p2 };
"""
    out = run_node(script, {"helpers.ts": helpers_ts})
    assert out == {
        "calls": 1,
        "beforeResolve": False,
        "afterAwait": True,
        "samePromise": True,
    }


def test_run_secret_audit_aggregator_and_sas_and_jwk_in_node() -> None:
    helpers_ts = extract_added_file(
        "paperclip-secret-redaction-boundaries.patch",
        "server/src/secret-redaction-helpers.ts",
    )
    script = """
const h = await import(urls["helpers.ts"]);
const agg = h.createRunSecretAuditAggregator();
agg.record(["api_key"], "run_log:stdout");
agg.record(["connection_string", "private_key"], "run_log:stderr");
const first = agg.takeSummary();
const second = agg.takeSummary();

const sasOut = h.applyExtraSecretPatterns(
  "DefaultEndpointsProtocol=https;SharedAccessSignature=sv=2024&ss=b&sig=SECRET999==;BlobEndpoint=https://x",
  new Set(),
);
const jwkOut = h.applyExtraSecretPatterns(
  'private_key: {"kty":"RSA","d":"SecretExponent123456"}',
  new Set(),
);
const envJwkOut = h.applyExtraSecretPatterns(
  'API_KEY={"kty":"RSA","d":"SecretExponent123456"}',
  new Set(),
);
const safePlaceholder = h.applyExtraSecretPatterns(
  "API_KEY=${MY_API_KEY}",
  new Set(),
);
return { first, second, sasOut, jwkOut, envJwkOut, safePlaceholder };
"""
    out = run_node(script, {"helpers.ts": helpers_ts})
    assert out["first"] == {
        "categories": ["api_key", "connection_string", "private_key"],
        "surfaces": ["run_log:stderr", "run_log:stdout"],
        "count": 2,
    }
    assert out["second"] is None
    assert "SECRET999" not in out["sasOut"]
    assert "SharedAccessSignature=***REDACTED***" in out["sasOut"]
    assert "SecretExponent123456" not in out["jwkOut"]
    assert "SecretExponent123456" not in out["envJwkOut"]
    assert out["safePlaceholder"] == "API_KEY=${MY_API_KEY}"
