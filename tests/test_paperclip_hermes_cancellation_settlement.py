"""Unit tests for the Paperclip Hermes cancellation settlement patch."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

PATCH_PATH = (
    Path(__file__).resolve().parents[1]
    / "components/orchestration/paperclip/image/paperclip-hermes-cancellation-settlement.patch"
)

GATEWAY_DEFAULTS_PATH = (
    Path(__file__).resolve().parents[1]
    / "components/agent-runtime/hermes/deploy/hermes-gateway.json"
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


def test_expired_prior_boot_legacy_stop_proof(tmp_path: Path) -> None:
    stop_section = _patch_section("server/src/services/agent-execution-stop.ts")
    active = "\n".join(
        line
        for line in stop_section.splitlines()
        if line.startswith(("+", " ")) and not line.lstrip("+ ").startswith("//")
    )
    assert "hasExpiredPriorBootLegacyStopProof(run, legacyControllerBootId, now)" in (
        active
    )
    assert "!await runUsedConversationAdapter(db, run)" in active

    # The wait is long enough only while it exceeds Campo's own run limit.
    limit = json.loads(GATEWAY_DEFAULTS_PATH.read_text(encoding="utf-8"))
    assert limit["stack_hermes_gateway_timeout_seconds"] < 24 * 60 * 60

    helper_ts = _reconstruct_hunk(
        stop_section,
        "type PriorBootLegacyRun = {",
        "/** Cancellation changes admission.",
    )
    probe = """
import assert from "node:assert/strict";
import { stripTypeScriptTypes } from "node:module";
const js = stripTypeScriptTypes(process.env.HELPER_TS, { mode: "strip" })
  .replace("export function hasExpiredPriorBootLegacyStopProof", "function hasExpiredPriorBootLegacyStopProof");
const fn = new Function(js + "; return hasExpiredPriorBootLegacyStopProof;")();

const now = new Date("2026-12-21T14:00:00Z");
const expired = new Date("2026-12-11T03:25:00Z");
const future = new Date("2026-12-21T14:05:00Z");
const base = {
  runtimeMode: "legacy",
  status: "cancelled",
  finishedAt: new Date("2026-12-11T03:24:48Z"),
  processPid: null,
  processGroupId: null,
  controllerBootId: "old-boot",
  controllerLeaseExpiresAt: expired,
  resultJson: { reassignmentStopConfirmed: true },
};

// Positive cases.
assert.equal(fn(base, "current-boot", now), true);
assert.equal(
  fn(
    {
      ...base,
      resultJson: { cancellation: { source: "control_plane", expected: true } },
    },
    "current-boot",
    now,
  ),
  true,
);

// A stop request is no proof that the remote run ended, so a recent run waits a day.
const dayAgo = (minutes) => new Date(now.getTime() - (24 * 60 + minutes) * 60_000);
assert.equal(fn({ ...base, finishedAt: dayAgo(-1) }, "current-boot", now), false);
assert.equal(fn({ ...base, finishedAt: dayAgo(1) }, "current-boot", now), true);
// The newer adapter reports the stop itself, so its word is needed at any age.
assert.equal(
  fn(
    { ...base, resultJson: { ...base.resultJson, executionCancellation: { state: "requested" } } },
    "current-boot",
    now,
  ),
  false,
);

// Earlier versions of that adapter gave an unconfirmed stop only as a status.
assert.equal(
  fn(
    {
      ...base,
      resultJson: {
        ...base.resultJson, run_id: "remote-run-1", status: "cancellation_unconfirmed",
        last_event: null, final_status: null,
      },
    },
    "current-boot",
    now,
  ),
  false,
);

// Negative cases (fail closed).
assert.equal(fn(base, "old-boot", now), false, "same boot must fail closed");
assert.equal(fn({ ...base, controllerLeaseExpiresAt: future }, "current-boot", now), false);
assert.equal(fn({ ...base, controllerBootId: null }, "current-boot", now), false);
assert.equal(fn({ ...base, controllerLeaseExpiresAt: null }, "current-boot", now), false);
assert.equal(fn({ ...base, finishedAt: null }, "current-boot", now), false);
assert.equal(fn({ ...base, processPid: 1234 }, "current-boot", now), false);
assert.equal(fn({ ...base, processGroupId: 1234 }, "current-boot", now), false);
assert.equal(fn({ ...base, resultJson: {} }, "current-boot", now), false);
assert.equal(
  fn({ ...base, resultJson: { cancellation: { source: "control_plane", expected: false } } }, "current-boot", now),
  false,
);
assert.equal(fn({ ...base, runtimeMode: "native" }, "current-boot", now), false);
assert.equal(fn({ ...base, status: "running" }, "current-boot", now), false);
"""
    _run_node_probe(tmp_path, probe, {"HELPER_TS": helper_ts})


def test_hermes_gateway_cancel_helper_and_opt_in(tmp_path: Path) -> None:
    exec_section = _patch_section(
        "packages/adapters/hermes/src/gateway/server/execute.ts"
    )
    active = "\n".join(
        line
        for line in exec_section.splitlines()
        if line.startswith(("+", " ")) and not line.lstrip("+ ").startswith("//")
    )
    assert active.index("await ctx.onCancellationReady?.();") < active.index(
        "let runId: string | null = null;"
    )
    assert "if (ctx.signal.aborted)" in active
    assert 'if (outcome === "aborted")' in active
    assert 'ctx.signal.removeEventListener("abort", onAbort)' in active

    helper_ts = _reconstruct_hunk(
        exec_section,
        "/** Ask Hermes to stop a run.",
        "function redactErrorMessage(",
    )
    probe = """
import assert from "node:assert/strict";
import { stripTypeScriptTypes } from "node:module";

const js = stripTypeScriptTypes(process.env.HELPER_TS, { mode: "strip" });
const TERMINAL_STATUSES = new Set(["completed", "failed", "error", "cancelled", "canceled", "stopped", "interrupted"]);
const makeHelper = (stopResponse, finalStatus) =>
  new Function(
    "stopRun",
    "extractStatus",
    "TERMINAL_STATUSES",
    "fetchFinalStatus",
    "STOP_GRACE_MS",
    "redactForLog",
    "sanitizeSensitiveText",
    "extractRuntime",
    "extractModel",
    "parseUsage",
    "parseCostUsd",
    js + "; return cancelRemoteHermesRun;",
  )(
    async () => stopResponse,
    (v) => v?.status ?? null,
    TERMINAL_STATUSES,
    async () => finalStatus,
    500,
    (v) => v,
    (s) => s,
    (v) => ({ provider: v?.provider ?? null }),
    (v) => v?.model ?? null,
    (v) => v?.usage,
    (v) => v?.cost_usd ?? null,
  );

const args = {
  ctx: {},
  baseUrl: new URL("http://127.0.0.1:9999"),
  headers: {},
  runId: "r-1",
  state: { lastEventName: "running" },
  strategy: "run",
  sessionKey: "sk-1",
  redactText: (s) => s,
};

// Confirmed terminal status from /stop acknowledges cancellation.
const ack1 = await makeHelper({ status: "cancelled" }, null)(args);
assert.equal(ack1.errorCode, "hermes_gateway_cancelled");
assert.equal(ack1.resultJson.executionCancellation.state, "acknowledged");

// Confirmed terminal status from follow-up poll acknowledges cancellation.
const ack2 = await makeHelper({ status: "stopping" }, {
  status: "cancelled", provider: "openrouter", model: "example/model-a",
  usage: { inputTokens: 5, outputTokens: 2 }, cost_usd: 0.25,
})(args);
assert.equal(ack2.resultJson.executionCancellation.state, "acknowledged");
// The final status is the only report of what the stopped run used.
assert.deepEqual(
  [ack2.usage, ack2.costUsd, ack2.model, ack2.provider, ack2.biller],
  [{ inputTokens: 5, outputTokens: 2 }, 0.25, "example/model-a", "openrouter", "openrouter"],
);

// Unconfirmed stop (null final status) fails closed without acknowledgement.
const unconfirmed = await makeHelper({ status: "stopping" }, null)(args);
assert.equal(unconfirmed.errorCode, "hermes_gateway_cancelled");
assert.equal(unconfirmed.resultJson.executionCancellation.state, "requested");
assert.equal(unconfirmed.provider, "hermes_gateway");
assert.equal("costUsd" in unconfirmed, false);
"""
    _run_node_probe(tmp_path, probe, {"HELPER_TS": helper_ts})


def test_stop_requests_have_deadlines_and_timeouts_confirm_a_late_stop() -> None:
    section = _patch_section("packages/adapters/hermes/src/gateway/server/execute.ts")
    added = "\n".join(line[1:] for line in section.splitlines() if line.startswith("+"))
    assert "signal: AbortSignal.timeout(STOP_GRACE_MS)," in added
    assert "signal: AbortSignal.timeout(Math.max(1, deadline - Date.now()))," in added
    assert "signal: createController.signal," in added
    assert (
        "...(ctx.signal?.aborted ? cancellationRecord(finalStatus !== null) : {}),"
        in added
    )
    assert 'status: "cancellation_unconfirmed", ...cancellationRecord(false)' in added
