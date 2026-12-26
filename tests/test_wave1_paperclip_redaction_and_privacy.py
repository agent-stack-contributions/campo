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
    { providerMessageId: "m-del", publicationId: "pub-1" },
    { providerMessageId: "m-gone", publicationId: "pub-2" },
    { providerMessageId: "m-edit", publicationId: "pub-3" },
    { providerMessageId: "m-fail", publicationId: "pub-4" },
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
    assert "await notifyChatPublicationWork(tx);" in patch
    assert 'action: "chat.publication_suppressed_private"' in patch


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
