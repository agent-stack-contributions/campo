"""Executable Wave 1 reliability tests for Zulip liveness and wake-up policy."""

from __future__ import annotations

import datetime as dt
import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from control_plane.host.zulip_health import (
    check_zulip_receiver_health,
    evaluate_zulip_receiver_health,
)
from control_plane.host.zulip_paperclip import _evaluate_endpoint_check
from tests.test_host_zulip_paperclip import _host_cfg

IMAGE = Path(__file__).resolve().parents[1] / "components/orchestration/paperclip/image"


def extract_added_file(patch_name: str, rel_path: str) -> str:
    """Extract the full contents of a newly added file from a unified diff."""
    patch_text = (IMAGE / patch_name).read_text(encoding="utf-8")
    marker = f"diff --git a/{rel_path} b/{rel_path}\n"
    start = patch_text.index(marker)
    next_diff = patch_text.find("\ndiff --git ", start + len(marker))
    section = patch_text[start:] if next_diff == -1 else patch_text[start:next_diff]
    lines: list[str] = []
    in_hunk = False
    for line in section.splitlines():
        if line.startswith("@@ "):
            in_hunk = True
            continue
        if in_hunk and line.startswith("+"):
            lines.append(line[1:])
    assert lines, f"No added lines found for {rel_path}"
    return "\n".join(lines) + "\n"


def _extract_added_lines(patch_name: str, rel_path: str) -> str:
    """Extract all added lines for a file section from a unified diff."""
    patch_text = (IMAGE / patch_name).read_text(encoding="utf-8")
    marker = f"diff --git a/{rel_path} b/{rel_path}\n"
    start = patch_text.index(marker)
    next_diff = patch_text.find("\ndiff --git ", start + len(marker))
    section = patch_text[start:] if next_diff == -1 else patch_text[start:next_diff]
    lines: list[str] = []
    in_hunk = False
    for line in section.splitlines():
        if line.startswith("@@ "):
            in_hunk = True
            continue
        if in_hunk and line.startswith("+"):
            lines.append(line[1:])
    return "\n".join(lines) + "\n"


def run_node(script: str, modules: dict[str, str]) -> dict[str, Any]:
    """Strip TypeScript types from patch modules and execute them under Node.js."""
    node = shutil.which("node")
    if not node:
        pytest.skip("node is required to execute Paperclip TypeScript helpers")
    payload = json.dumps({"modules": modules, "script": script})
    driver = r"""
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");
const { pathToFileURL } = require("node:url");
const { stripTypeScriptTypes } = require("node:module");

const input = JSON.parse(fs.readFileSync(0, "utf8"));
const dir = fs.mkdtempSync(path.join(os.tmpdir(), "campo-w1-ts-"));
(async () => {
  try {
    const urls = {};
    for (const [name, source] of Object.entries(input.modules)) {
      const js = name.endsWith(".ts")
        ? stripTypeScriptTypes(source, { mode: "strip" })
        : source;
      const file = path.join(dir, name.replace(/\.ts$/, ".mjs"));
      fs.writeFileSync(file, js, "utf8");
      urls[name] = pathToFileURL(file).href;
    }
    const runner = new Function("urls", "return (async () => {\n" + input.script + "\n})();");
    const result = await runner(urls);
    process.stdout.write(JSON.stringify(result));
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
"""
    proc = subprocess.run(  # noqa: S603 -- fixed local node binary executing repo patch code
        [node, "-e", driver],
        input=payload,
        text=True,
        capture_output=True,
        check=True,
    )
    return dict(json.loads(proc.stdout))


def test_evaluate_zulip_receiver_health_flags_stale_and_respects_startup_grace(
    tmp_path: Path,
) -> None:
    now = dt.datetime.now(dt.UTC)
    fresh = (now - dt.timedelta(seconds=20)).isoformat()
    stale = (now - dt.timedelta(seconds=240)).isoformat()

    ok, detail = evaluate_zulip_receiver_health(
        {
            "receiverHealth": {
                "lastPollOkAt": fresh,
                "consecutiveFailures": 0,
                "pollStale": False,
            }
        }
    )
    assert ok is True
    assert detail == ""

    # Fresh queueRegisteredAt with no lastPollOkAt stays healthy during startup grace.
    ok_grace, _ = evaluate_zulip_receiver_health(
        {
            "receiverHealth": {
                "lastPollOkAt": None,
                "queueRegisteredAt": fresh,
                "consecutiveFailures": 0,
                "pollStale": False,
            }
        }
    )
    assert ok_grace is True

    # Failures prevent queueRegisteredAt from hiding staleness.
    ok_fail, detail_fail = evaluate_zulip_receiver_health(
        {
            "receiverHealth": {
                "lastPollOkAt": stale,
                "queueRegisteredAt": fresh,
                "lastPollError": "Zulip event poll timed out",
                "consecutiveFailures": 1,
                "pollStale": False,
            }
        }
    )
    assert ok_fail is False
    assert "stale" in detail_fail

    ok_flag, detail_flag = evaluate_zulip_receiver_health(
        {
            "receiverHealth": {
                "lastPollOkAt": stale,
                "lastPollError": "Zulip event poll timed out",
                "consecutiveFailures": 1,
                "pollStale": True,
            }
        }
    )
    assert ok_flag is False
    assert "timed out" in detail_flag

    cfg = _host_cfg(tmp_path)
    profile = cfg.hermes.profiles[0]
    failed = check_zulip_receiver_health(
        profile.id,
        "paperclip endpoint (lead)",
        "active",
        {"receiverHealth": {"lastPollOkAt": stale, "pollStale": True}},
    )
    assert failed is not None
    assert failed.ok is False

    check = _evaluate_endpoint_check(
        cfg,
        profile,
        "agent-1",
        {
            "status": "active",
            "botUsername": "lead",
            "receiverHealth": {"lastPollOkAt": stale, "pollStale": True},
        },
    )
    assert check.ok is False
    assert "poll stale" in check.detail


def test_zulip_receiver_health_and_catchup_executed_in_node() -> None:
    added = _extract_added_lines(
        "paperclip-zulip-bridge-liveness-catchup.patch",
        "server/src/services/zulip/receiver.ts",
    )
    start_const = added.index("export const ZULIP_POLL_TIMEOUT_MS")
    end_iface = added.index("  loadState?:")
    health_ts = (
        "const redactSensitiveText = (s: string) => s;\n" + added[start_const:end_iface]
    )

    catchup_start = added.index("  private async persistState(")
    catchup_end = added.index("    if (this.loadState) {")
    methods_block = added[catchup_start:catchup_end]
    methods_start = methods_block.index("  private async persistState(")
    receiver_harness_ts = (
        "const logger = { warn() {} };\n"
        "const redactSensitiveText = (s: string) => s;\n"
        "const ZULIP_HEARTBEAT_PERSIST_INTERVAL_MS = 15_000;\n"
        "export class CatchUpHarness {\n"
        "  state: any;\n"
        "  client: any;\n"
        "  endpointId = 'ep-1';\n"
        "  botUserId = '99';\n"
        "  maxCatchUpMessages = 3;\n"
        "  maxCatchUpAgeMs = 24 * 60 * 60_000;\n"
        "  lastPersistedPollOkMs = 0;\n"
        "  saveState: any;\n"
        "  assertOwned = async () => true;\n"
        "  isCatchUpMessageAllowed?: any;\n"
        "  onMessage: any;\n"
        "  now: () => number;\n"
        "  constructor(opts: any) {\n"
        "    this.state = { lastIngestedMessageId: opts.anchor, lastPollAttemptAt: null, lastPollOkAt: null, lastIngestAt: null, lastPollError: null, consecutiveFailures: 0, queueRegisteredAt: null };\n"
        "    this.client = opts.client;\n"
        "    this.saveState = opts.saveState;\n"
        "    this.onMessage = opts.onMessage;\n"
        "    this.now = () => opts.nowMs;\n"
        "  }\n"
        "  runCatchUp(signal: AbortSignal) { return this.catchUpMissedMessages(signal); }\n"
        + methods_block[methods_start:]
        + "\n  }\n}\n"
    )
    script = """
const { computeZulipReceiverHealth } = await import(urls["health.ts"]);
const { CatchUpHarness } = await import(urls["catchup.ts"]);

const nowMs = Date.parse("2026-12-26T12:00:00Z");
const freshIso = new Date(nowMs - 30_000).toISOString();
const oldDate = new Date(nowMs - 600_000);

const health = {
  // Upgraded endpoint: lastPollOkAt null, queue registered 30s ago -> healthy.
  upgradedHealthy: computeZulipReceiverHealth(
    { lastPollOkAt: null, queueRegisteredAt: freshIso, consecutiveFailures: 0 },
    { status: "active", activatedAt: oldDate, updatedAt: oldDate },
    nowMs,
  ).pollStale,
  // Restarted endpoint: lastPollOkAt stale, new queue registered 30s ago, 0 failures -> healthy.
  restartedGrace: computeZulipReceiverHealth(
    { lastPollOkAt: oldDate.toISOString(), queueRegisteredAt: freshIso, consecutiveFailures: 0 },
    { status: "active", activatedAt: oldDate, updatedAt: oldDate },
    nowMs,
  ).pollStale,
  // Failing loop: queueRegisteredAt fresh but consecutiveFailures > 0 -> stale.
  failingNotMasked: computeZulipReceiverHealth(
    { lastPollOkAt: oldDate.toISOString(), queueRegisteredAt: freshIso, consecutiveFailures: 2 },
    { status: "active", activatedAt: oldDate, updatedAt: oldDate },
    nowMs,
  ).pollStale,
  // No queue registered yet, activated long ago -> stale.
  neverRegisteredStale: computeZulipReceiverHealth(
    { lastPollOkAt: null, queueRegisteredAt: null, consecutiveFailures: 0 },
    { status: "active", activatedAt: oldDate, updatedAt: oldDate },
    nowMs,
  ).pollStale,
};

// Build 5 older-than-24h messages followed by 4 recent messages; cap is 3.
const oldTs = Math.floor((nowMs - 30 * 3600_000) / 1000);
const freshTs = Math.floor((nowMs - 60_000) / 1000);
const allMsgs = [];
for (let id = 11; id <= 15; id += 1) {
  allMsgs.push({ message: { id, sender_id: 1, timestamp: oldTs }, flags: [] });
}
allMsgs.push({ message: { id: 16, sender_id: 99, timestamp: freshTs }, flags: [] }); // bot self
for (let id = 17; id <= 20; id += 1) {
  allMsgs.push({ message: { id, sender_id: 1, timestamp: freshTs }, flags: [] });
}
const dispatched = [];
const harness = new CatchUpHarness({
  anchor: 10,
  nowMs,
  client: {
    getMessagesSince: async (anchor) => {
      const rest = allMsgs.filter((m) => m.message.id > anchor).slice(0, 3);
      const last = rest[rest.length - 1]?.message.id ?? anchor;
      return { messages: rest, foundNewest: last >= 20 };
    },
  },
  saveState: async () => {},
  onMessage: async (raw) => { dispatched.push(raw.id); },
});
await harness.runCatchUp(new AbortController().signal);
return {
  health,
  dispatched,
  watermark: harness.state.lastIngestedMessageId,
};
"""
    res = run_node(
        script,
        {"health.ts": health_ts, "catchup.ts": receiver_harness_ts},
    )
    assert res["health"] == {
        "upgradedHealthy": False,
        "restartedGrace": False,
        "failingNotMasked": True,
        "neverRegisteredStale": True,
    }
    # All 5 stale messages + 1 bot self-message skipped without eating the cap of 3!
    # Messages 17, 18, 19 dispatched; stops before 20 so 20 is NOT dropped past watermark.
    assert res["dispatched"] == [17, 18, 19]
    assert res["watermark"] == 19


def test_wakeup_reconciliation_policy_executed_in_node() -> None:
    policy_ts = extract_added_file(
        "paperclip-wakeup-reconciliation-coalescing.patch",
        "server/src/services/heartbeat/wakeup-reconciliation-policy.ts",
    )
    script = """
const p = await import(urls["policy.ts"]);
const t0 = new Date("2026-12-26T10:00:00Z");
const tCancel = new Date("2026-12-26T10:05:00Z");
const tAfter = new Date("2026-12-26T10:06:00Z");
const tBefore = new Date("2026-12-26T10:04:00Z");

const terminalCancelled = p.resolveIssueTerminalAt({
  status: "cancelled",
  completedAt: t0,
  cancelledAt: tCancel,
  updatedAt: tAfter,
});
const terminalDone = p.resolveIssueTerminalAt({
  status: "done",
  completedAt: tCancel,
  cancelledAt: null,
  updatedAt: tAfter,
});

return {
  cancelledUsesCancelledAt: terminalCancelled.toISOString() === tCancel.toISOString(),
  doneUsesCompletedAt: terminalDone.toISOString() === tCancel.toISOString(),
  cancelPreTerminalWake: p.shouldCancelWakeupOnReconciliation({
    reasonCode: "issue_cancelled",
    requestedAt: tBefore,
    terminalAt: tCancel,
    agentId: "a1",
  }),
  keepPostTerminalWake: p.shouldCancelWakeupOnReconciliation({
    reasonCode: "issue_cancelled",
    requestedAt: tAfter,
    terminalAt: tCancel,
    agentId: "a1",
  }),
  keepChatCompletionWake: p.shouldCancelWakeupOnReconciliation({
    reasonCode: "issue_completed",
    requestedAt: tBefore,
    terminalAt: tCancel,
    idempotencyKey: "chat-completion:run-1",
    agentId: "a1",
  }),
  keepChatCompletionRun: p.shouldCancelRunOnReconciliation({
    reasonCode: "issue_completed",
    createdAt: tBefore,
    terminalAt: tCancel,
    linkedWakeIdempotencyKeys: ["chat-completion:run-1"],
    agentId: "a1",
  }),
  keepPostTerminalLinkedRun: p.shouldCancelRunOnReconciliation({
    reasonCode: "issue_cancelled",
    createdAt: tBefore,
    terminalAt: tCancel,
    hasPostTerminalWake: true,
    agentId: "a1",
  }),
  cancelPreTerminalRun: p.shouldCancelRunOnReconciliation({
    reasonCode: "issue_cancelled",
    createdAt: tBefore,
    terminalAt: tCancel,
    linkedWakeIdempotencyKeys: ["normal:1"],
    agentId: "a1",
  }),
  reassignKeepsReviewer: p.shouldCancelWakeupOnReconciliation({
    reasonCode: "reassigned",
    requestedAt: tBefore,
    agentId: "rev-1",
    preservedAgentIds: ["eng-2", "rev-1"],
  }),
  reassignKeepsUnblock: p.shouldCancelWakeupOnReconciliation({
    reasonCode: "reassigned",
    requestedAt: tBefore,
    reason: "issue_unblock_requested",
    agentId: "lead-1",
    preservedAgentIds: ["eng-2"],
  }),
  waitReasonLock: p.deriveWakeupWaitReason({ activeExecutionRun: true }),
  waitReasonRetry: p.deriveWakeupWaitReason({ status: "scheduled_retry" }),
  merged: p.mergeCoalescedWakeFields(
    {},
    { completedChildIssueId: "c1", wakeReason: "issue_children_completed" },
    { completedChildIssueId: "c2", resolvedBlockerIssueId: "b1", wakeReason: "issue_commented" },
  ),
};
"""
    res = run_node(script, {"policy.ts": policy_ts})
    assert res["cancelledUsesCancelledAt"] is True
    assert res["doneUsesCompletedAt"] is True
    assert res["cancelPreTerminalWake"] is True
    assert res["keepPostTerminalWake"] is False
    assert res["keepChatCompletionWake"] is False
    assert res["keepChatCompletionRun"] is False
    assert res["keepPostTerminalLinkedRun"] is False
    assert res["cancelPreTerminalRun"] is True
    assert res["reassignKeepsReviewer"] is False
    assert res["reassignKeepsUnblock"] is False
    assert res["waitReasonLock"] == "issue_execution_lock_held"
    assert res["waitReasonRetry"] == "scheduled_retry_backoff"
    assert res["merged"] == {
        "completedChildIssueIds": ["c1", "c2"],
        "completedChildIssueId": "c2",
        "resolvedBlockerIssueIds": ["b1"],
        "resolvedBlockerIssueId": "b1",
        "coalescedWakeReasons": ["issue_children_completed", "issue_commented"],
    }


def test_wakeup_sql_and_queue_retry_promotion_wiring() -> None:
    patch = (IMAGE / "paperclip-wakeup-reconciliation-coalescing.patch").read_text(
        encoding="utf-8"
    )
    assert "promotedRetry: promotingRetry" in patch
    assert 'queueOutcome.kind === "coalesced" && !queueOutcome.promotedRetry' in patch
    assert "terminalAt: resolveIssueTerminalAt(updated)" in patch
    assert (
        "coalesce(${agentWakeupRequests.idempotencyKey}, '') like 'chat-completion:%'"
        in patch
    )
    assert (
        "coalesce(${agentWakeupRequests.reason}, '') = 'issue_children_completed'"
        in patch
    )
    assert "coalesce(w.idempotency_key, '') like 'chat-completion:%'" in patch
    assert "mergeCoalescedTargetWithRetries(" in patch
    assert "w.requested_at >" in patch


def test_coalesced_retry_merge_order_newest_wins_in_node() -> None:
    policy_ts = extract_added_file(
        "paperclip-wakeup-reconciliation-coalescing.patch",
        "server/src/services/heartbeat/wakeup-reconciliation-policy.ts",
    )
    script = """
const p = await import(urls["policy.ts"]);
const target = { completedChildIssueId: "c1", wakeReason: "issue_children_completed", note: "target" };
const olderRetry = {
  createdAt: "2026-12-26T10:01:00Z",
  contextSnapshot: { completedChildIssueId: "c2", wakeReason: "retry_old", note: "old" },
};
const newerRetry = {
  createdAt: "2026-12-26T10:02:00Z",
  contextSnapshot: { completedChildIssueId: "c3", wakeReason: "retry_new", note: "mid" },
};
const newestIncoming = {
  completedChildIssueId: "c4",
  wakeReason: "issue_commented",
  note: "newest",
};
const merged = p.mergeCoalescedTargetWithRetries(
  target,
  [newerRetry, olderRetry], // intentionally unsorted
  newestIncoming,
  (existing, incoming) => p.mergeCoalescedWakeFields({ ...existing, ...incoming }, existing, incoming),
);
const nullIdemCancelled = p.shouldCancelWakeupOnReconciliation({
  reasonCode: "issue_completed",
  requestedAt: new Date("2026-12-26T09:59:00Z"),
  terminalAt: new Date("2026-12-26T10:00:00Z"),
  idempotencyKey: null,
  reason: null,
  agentId: "a1",
});
return { merged, nullIdemCancelled };
"""
    res = run_node(script, {"policy.ts": policy_ts})
    assert res["nullIdemCancelled"] is True
    assert res["merged"]["note"] == "newest"
    assert res["merged"]["completedChildIssueId"] == "c4"
    assert res["merged"]["completedChildIssueIds"] == ["c1", "c2", "c3", "c4"]
    assert res["merged"]["coalescedWakeReasons"] == [
        "issue_children_completed",
        "retry_old",
        "retry_new",
        "issue_commented",
    ]
