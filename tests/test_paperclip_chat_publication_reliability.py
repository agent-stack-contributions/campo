"""Unit tests for the Paperclip chat workflow publication reliability patch."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

PATCH_PATH = (
    Path(__file__).resolve().parents[1]
    / "components/orchestration/paperclip/image/paperclip-chat-workflow-publication-reliability.patch"
)


def _patch_section(file_path: str) -> str:
    patch = PATCH_PATH.read_text(encoding="utf-8")
    return patch.split(f"+++ b/{file_path}\n", 1)[1].split("diff --git ", 1)[0]


def _reconstruct_hunk(section: str, start_marker: str, end_marker: str) -> str:
    lines = [
        line[1:]
        for line in section.splitlines()
        if not line.startswith(("-", "@@", "---", "+++"))
        and line.startswith((" ", "+"))
    ]
    text = "\n".join(lines)
    start = text.index(start_marker)
    end = text.index(end_marker, start)
    return text[start:end]


def _run_node_probe(tmp_path: Path, script: str, env: dict[str, str]) -> None:
    node = shutil.which("node")
    assert node, "node binary required on PATH"
    probe = tmp_path / "probe.mjs"
    probe.write_text(script, encoding="utf-8")
    subprocess.run(  # noqa: S603 -- runs local unit probe against patched TypeScript slice
        [node, str(probe)],
        env={**os.environ, **env},
        check=True,
        timeout=20,
    )


def test_disposition_repair_fails_closed_without_retry_of_run_id(
    tmp_path: Path,
) -> None:
    issues_section = _patch_section("server/src/services/issues.ts")
    # Structural guard: disposition-repair branch delegates solely to
    # resolveAttestedDispositionRepairPriorRunId and never scans earlier runs.
    branch_start = issues_section.index(
        "if (isDispositionRepairWakeContext(snapshot)) {"
    )
    branch_end = issues_section.index(
        "if (isScheduledMonitorWakeContext(snapshot)) {", branch_start
    )
    repair_branch = issues_section[branch_start:branch_end]
    active_branch = "\n".join(
        line
        for line in repair_branch.splitlines()
        if line.startswith(("+", " ")) and not line.lstrip("+ ").startswith("//")
    )
    assert "resolveAttestedDispositionRepairPriorRunId(" in active_branch
    assert "resolveWorkflowChatOriginRun(" not in active_branch

    helper_ts = _reconstruct_hunk(
        issues_section,
        "export async function resolveAttestedDispositionRepairPriorRunId(",
        "async function resolveChatOriginPublicationBindingsDetailedInternal(",
    )
    probe = """
import assert from "node:assert/strict";
import { stripTypeScriptTypes } from "node:module";

const js = stripTypeScriptTypes(process.env.HELPER_TS, { mode: "strip" })
  .replace("export async function resolveAttestedDispositionRepairPriorRunId", "async function resolveAttestedDispositionRepairPriorRunId");

const noop = (...args) => ({ op: "expr", args });
const table = (name) => new Proxy({}, { get: (_t, prop) => `${name}.${String(prop)}` });
const makeDb = (wakeRow, priorRunRow, calls) => ({
  select(fields) {
    return {
      from(tbl) {
        const key = tbl === agentWakeupRequests ? "wake" : "run";
        calls.push({ key, fields });
        return {
          where() {
            return {
              limit: async () => {
                const row = key === "wake" ? wakeRow : priorRunRow;
                return row ? [row] : [];
              },
            };
          },
        };
      },
    };
  },
});

const agentWakeupRequests = table("agent_wakeup_requests");
const heartbeatRuns = table("heartbeat_runs");
const UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

const fn = new Function(
  "and",
  "eq",
  "inArray",
  "like",
  "lt",
  "ne",
  "or",
  "sql",
  "agentWakeupRequests",
  "heartbeatRuns",
  "readStringFromRecord",
  "isUuidLike",
  js + "; return resolveAttestedDispositionRepairPriorRunId;",
)(
  noop,
  noop,
  noop,
  noop,
  noop,
  noop,
  noop,
  () => ({ op: "sql" }),
  agentWakeupRequests,
  heartbeatRuns,
  (rec, k) => (rec && typeof rec[k] === "string" && rec[k].trim() ? rec[k].trim() : null),
  (v) => UUID_RE.test(v),
);

const priorId = "11111111-1111-4111-8111-111111111111";
const baseInput = {
  companyId: "co-1",
  issueId: "iss-1",
  agentId: "ag-1",
  runId: "22222222-2222-4222-8222-222222222222",
  runCreatedAt: new Date("2026-12-21T12:00:00Z"),
  runRetryOfRunId: null,
};

// 1. Missing retryOfRunId in both wakeup payload and run row -> fails closed without scanning runs.
{
  const calls = [];
  const res = await fn(makeDb({ payload: { issueId: "iss-1" } }, { id: priorId }, calls), baseInput);
  assert.equal(res, null);
  assert.deepEqual(calls.map((c) => c.key), ["wake"]);
}

// 2. Non-UUID retryOfRunId -> fails closed without scanning runs.
{
  const calls = [];
  const res = await fn(makeDb({ payload: { retryOfRunId: "not-a-uuid" } }, { id: priorId }, calls), baseInput);
  assert.equal(res, null);
  assert.deepEqual(calls.map((c) => c.key), ["wake"]);
}

// 3. Missing wakeup row -> fails closed.
{
  const calls = [];
  const res = await fn(makeDb(null, { id: priorId }, calls), { ...baseInput, runRetryOfRunId: priorId });
  assert.equal(res, null);
  assert.deepEqual(calls.map((c) => c.key), ["wake"]);
}

// 4. Valid wakeup payload retryOfRunId with matching earlier run -> returns priorRun.id.
{
  const calls = [];
  const res = await fn(makeDb({ payload: { retryOfRunId: priorId } }, { id: priorId }, calls), baseInput);
  assert.equal(res, priorId);
  assert.deepEqual(calls.map((c) => c.key), ["wake", "run"]);
}

// 5. Delayed repair with null payload retryOfRunId and valid runRetryOfRunId -> returns priorRun.id.
{
  const calls = [];
  const res = await fn(
    makeDb({ payload: { issueId: "iss-1" } }, { id: priorId }, calls),
    { ...baseInput, runRetryOfRunId: priorId },
  );
  assert.equal(res, priorId);
  assert.deepEqual(calls.map((c) => c.key), ["wake", "run"]);
}
"""
    _run_node_probe(tmp_path, probe, {"HELPER_TS": helper_ts})


def test_monitor_presentation_gate_silences_repaired_intermediate_polls(
    tmp_path: Path,
) -> None:
    summary_section = _patch_section("server/src/services/heartbeat-run-summary.ts")
    summary_ts = _reconstruct_hunk(
        summary_section,
        "export function isScheduledMonitorWakeContext(",
        "export function isExternalChatPresentationContext(",
    )
    pub_section = _patch_section("server/src/services/chat-run-publications.ts")
    lineage_ts = _reconstruct_hunk(
        pub_section,
        "const MAX_MONITOR_REPAIR_LINEAGE_DEPTH = 16;",
        "export async function resolveChatRunPresentationAuthorization(",
    )
    gate_ts = _reconstruct_hunk(
        pub_section,
        "if (\n    await isScheduledMonitorWakeOrRepairRun(",
        "  if (\n    run?.resultJson?.finalizationReasonCode",
    )
    probe = """
import assert from "node:assert/strict";
import { stripTypeScriptTypes } from "node:module";

const summaryJs = stripTypeScriptTypes(process.env.SUMMARY_TS, { mode: "strip" })
  .replaceAll("export function ", "function ");
const lineageJs = stripTypeScriptTypes(process.env.LINEAGE_TS, { mode: "strip" })
  .replace("export async function isScheduledMonitorWakeOrRepairRun", "async function isScheduledMonitorWakeOrRepairRun");
const gateJs = stripTypeScriptTypes(
  "async function check(db, input, run) {\\n" + process.env.GATE_TS + "\\nreturn { reason: CHAT_RUN_PRESENTATION_AUTHORIZATION_REASON, denials: [] };\\n}",
  { mode: "strip" },
);

const record = (v) => (v && typeof v === "object" && !Array.isArray(v) ? v : {});
const CHAT_RUN_PRESENTATION_AUTHORIZATION_REASON = "chat_run_presentation";
const table = (name) => new Proxy({}, { get: (_t, prop) => `${name}.${String(prop)}` });
const heartbeatRuns = table("heartbeat_runs");
const issues = table("issues");
const noop = (...args) => ({ op: "expr", args });

const monitorSnap = { source: "issue.monitor", wakeReason: "issue_monitor_due" };
const repairSnap = { source: "issue.deliberate_wait_disposition_repair", wakeReason: "issue_disposition_repair" };
const chatSnap = { source: "chat:zulip", wakeReason: "chat_message_received" };

const monitorRun = {
  id: "11111111-1111-4111-8111-111111111111",
  agentId: "ag-1",
  contextSnapshot: monitorSnap,
  retryOfRunId: null,
  createdAt: new Date("2026-12-21T10:00:00Z"),
};
const repair1 = {
  id: "22222222-2222-4222-8222-222222222222",
  agentId: "ag-1",
  contextSnapshot: repairSnap,
  retryOfRunId: monitorRun.id,
  createdAt: new Date("2026-12-21T10:05:00Z"),
};
const repair2 = {
  id: "33333333-3333-4333-8333-333333333333",
  agentId: "ag-1",
  contextSnapshot: repairSnap,
  retryOfRunId: repair1.id,
  createdAt: new Date("2026-12-21T10:10:00Z"),
};
const chatRun = {
  id: "44444444-4444-4444-8444-444444444444",
  agentId: "ag-1",
  contextSnapshot: chatSnap,
  retryOfRunId: null,
  createdAt: new Date("2026-12-21T10:00:00Z"),
};
const repairOfChat = {
  id: "55555555-5555-4555-8555-555555555555",
  agentId: "ag-1",
  contextSnapshot: repairSnap,
  retryOfRunId: chatRun.id,
  createdAt: new Date("2026-12-21T10:05:00Z"),
};

const runsById = new Map([monitorRun, repair1, repair2, chatRun, repairOfChat].map((r) => [r.id, r]));

const makeDb = (issueRow) => ({
  select() {
    return {
      from(tbl) {
        return {
          where(cond) {
            return {
              limit: async () => {
                if (tbl === issues) return issueRow ? [issueRow] : [];
                const idArg = cond?.args?.[0]?.args?.[1];
                const row = runsById.get(idArg);
                return row ? [row] : [];
              },
            };
          },
        };
      },
    };
  },
});

const evaluate = new Function(
  "and",
  "eq",
  "heartbeatRuns",
  "issues",
  "record",
  "resolveAttestedDispositionRepairPriorRunId",
  "CHAT_RUN_PRESENTATION_AUTHORIZATION_REASON",
  summaryJs + "\\n" + lineageJs + "\\n" + gateJs + "\\nreturn check;",
)(
  noop,
  noop,
  heartbeatRuns,
  issues,
  record,
  async (_db, inp) => runsById.get(inp.runId)?.retryOfRunId ?? null,
  CHAT_RUN_PRESENTATION_AUTHORIZATION_REASON,
);

const base = { companyId: "co-1", issueId: "iss-1" };

// Direct monitor wake while open -> silenced.
assert.deepEqual(
  await evaluate(makeDb({ status: "in_progress", monitorNextCheckAt: null }), base, monitorRun),
  { reason: "internal_agent_write", denials: [] },
);
// Single-hop disposition repair of monitor wake while open -> silenced.
assert.deepEqual(
  await evaluate(makeDb({ status: "in_progress", monitorNextCheckAt: null }), base, repair1),
  { reason: "internal_agent_write", denials: [] },
);
// Single-hop disposition repair while done but monitorNextCheckAt still scheduled -> silenced.
assert.deepEqual(
  await evaluate(makeDb({ status: "done", monitorNextCheckAt: new Date("2026-12-21T12:00:00Z") }), base, repair1),
  { reason: "internal_agent_write", denials: [] },
);
// Multi-hop repair2 -> repair1 -> monitorRun while open -> silenced.
assert.deepEqual(
  await evaluate(makeDb({ status: "in_progress", monitorNextCheckAt: null }), base, repair2),
  { reason: "internal_agent_write", denials: [] },
);
// Repair of monitor wake once terminal/blocked with monitorNextCheckAt cleared -> allowed.
assert.deepEqual(
  await evaluate(makeDb({ status: "done", monitorNextCheckAt: null }), base, repair1),
  { reason: CHAT_RUN_PRESENTATION_AUTHORIZATION_REASON, denials: [] },
);
assert.deepEqual(
  await evaluate(makeDb({ status: "blocked", monitorNextCheckAt: null }), base, repair2),
  { reason: CHAT_RUN_PRESENTATION_AUTHORIZATION_REASON, denials: [] },
);
// Repair of ordinary chat:zulip run while issue is open -> NOT silenced by monitor gate.
assert.deepEqual(
  await evaluate(makeDb({ status: "in_progress", monitorNextCheckAt: null }), base, repairOfChat),
  { reason: CHAT_RUN_PRESENTATION_AUTHORIZATION_REASON, denials: [] },
);
// Depth-cap exhaustion (17-hop chain) fails closed into the monitor-silence gate.
let prevId = null;
let deepHead = null;
for (let i = 1; i <= 17; i += 1) {
  const id = `99999999-9999-4999-8999-${String(i).padStart(12, "0")}`;
  const row = {
    id,
    agentId: "ag-1",
    contextSnapshot: i === 1 ? chatSnap : repairSnap,
    retryOfRunId: prevId,
    createdAt: new Date(Date.UTC(2026, 11, 21, 10, i, 0)),
  };
  runsById.set(id, row);
  prevId = id;
  deepHead = row;
}
assert.deepEqual(
  await evaluate(makeDb({ status: "in_progress", monitorNextCheckAt: null }), base, deepHead),
  { reason: "internal_agent_write", denials: [] },
);
"""
    _run_node_probe(
        tmp_path,
        probe,
        {"SUMMARY_TS": summary_ts, "LINEAGE_TS": lineage_ts, "GATE_TS": gate_ts},
    )


def test_edit_window_expired_error_matcher(tmp_path: Path) -> None:
    err_section = _patch_section("server/src/services/chat-publication-errors.ts")
    matcher_lines = [
        line[1:]
        for line in err_section.splitlines()
        if line.startswith("+") and not line.startswith("+++")
    ]
    matcher_ts = "\n".join(
        matcher_lines[matcher_lines.index("const ZULIP_EDIT_WINDOW_EXPIRED_RE =") :]
    )
    probe = """
import assert from "node:assert/strict";
import { stripTypeScriptTypes } from "node:module";

const js = stripTypeScriptTypes(process.env.MATCHER_TS, { mode: "strip" })
  .replace("export function isEditWindowExpiredError", "function isEditWindowExpiredError");
const isEditWindowExpiredError = new Function(
  "structuredProviderErrors",
  js + "; return isEditWindowExpiredError;",
)((err) => (Array.isArray(err) ? err : [err]));

assert.equal(
  isEditWindowExpiredError({
    name: "ZulipApiError",
    status: 400,
    code: "BAD_REQUEST",
    message: "The time limit for editing this message has passed",
  }),
  true,
);
assert.equal(
  isEditWindowExpiredError({
    adapter: "zulip",
    statusCode: 400,
    code: "BAD_REQUEST",
    message: "time limit for editing this message has passed.",
  }),
  true,
);
assert.equal(
  isEditWindowExpiredError({
    name: "ZulipApiError",
    status: 404,
    code: "BAD_REQUEST",
    message: "The time limit for editing this message has passed",
  }),
  false,
);
assert.equal(
  isEditWindowExpiredError({
    name: "ZulipApiError",
    status: 500,
    code: "BAD_REQUEST",
    message: "The time limit for editing this message has passed",
  }),
  false,
);
assert.equal(
  isEditWindowExpiredError({
    name: "ZulipApiError",
    status: 400,
    code: "BAD_REQUEST",
    message: "Invalid narrow parameter",
  }),
  false,
);
assert.equal(
  isEditWindowExpiredError({
    name: "SlackApiError",
    status: 400,
    code: "BAD_REQUEST",
    message: "The time limit for editing this message has passed",
  }),
  false,
);
"""
    _run_node_probe(tmp_path, probe, {"MATCHER_TS": matcher_ts})


def test_patches_ship_the_database_tests_for_kept_replies() -> None:
    """The replies run against a database in the Paperclip source tree, not here."""
    test_file = "server/src/__tests__/chat-channels.integration.test.ts"
    origin = PATCH_PATH.with_name("paperclip-chat-workflow-origin-persistence.patch")
    for path, expected in (
        (origin, "answers a waiting direct message after a newer message"),
        (PATCH_PATH, "posts the answer to a finished task when Zulip no longer"),
        (PATCH_PATH, "Campo reserves one final answer per run and endpoint"),
    ):
        section = path.read_text(encoding="utf-8").split(f"+++ b/{test_file}\n", 1)[1]
        assert expected in section.split("diff --git ", 1)[0]
