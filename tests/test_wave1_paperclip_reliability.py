"""Wave 1 reliability checks for Paperclip patches and host Zulip health."""

from __future__ import annotations

import datetime as dt
import os
import shutil
import subprocess
from pathlib import Path

from control_plane.host.zulip_health import evaluate_zulip_receiver_health
from control_plane.host.zulip_paperclip import _evaluate_endpoint_check
from tests.test_host_zulip_paperclip import _host_cfg

IMAGE = Path(__file__).resolve().parents[1] / "components/orchestration/paperclip/image"


def _added(patch_name: str, file_path: str) -> str:
    patch = (IMAGE / patch_name).read_text(encoding="utf-8")
    section = patch.split(f"+++ b/{file_path}\n", 1)[1].split("diff --git ", 1)[0]
    return "\n".join(line[1:] for line in section.splitlines() if line.startswith("+"))


def test_evaluate_zulip_receiver_health_flags_stale_poll_even_when_active() -> None:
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
    assert "stale" in detail_flag
    assert "timed out" in detail_flag

    ok_age, detail_age = evaluate_zulip_receiver_health(
        {
            "receiverHealth": {
                "lastPollOkAt": stale,
                "consecutiveFailures": 0,
                "pollStale": False,
            }
        }
    )
    assert ok_age is False
    assert "lastPollOkAt" in detail_age

    ok_err, detail_err = evaluate_zulip_receiver_health(
        {
            "receiverHealth": {
                "lastPollOkAt": fresh,
                "lastPollError": "HTTP 502 Bad Gateway",
                "consecutiveFailures": 3,
                "pollStale": False,
            }
        }
    )
    assert ok_err is False
    assert "3x" in detail_err


def test_doctor_endpoint_check_fails_when_zulip_poll_is_stale(tmp_path: Path) -> None:
    config = _host_cfg(tmp_path)
    profile = config.hermes.profiles[0]
    stale = (dt.datetime.now(dt.UTC) - dt.timedelta(seconds=300)).isoformat()
    result = _evaluate_endpoint_check(
        config,
        profile,
        "agent-lead",
        {
            "status": "active",
            "botUsername": "lead-bot@zulip.example.internal",
            "allowAgentMentions": True,
            "maxAgentHandoffs": 12,
            "agentHandoffWindowSeconds": 900,
            "receiverHealth": {
                "lastPollOkAt": stale,
                "pollStale": True,
                "lastPollError": "Zulip event poll timed out",
            },
        },
    )
    assert result.ok is False
    assert "event poll stale" in result.detail


def test_wave1_patches_are_registered_for_reporting_line() -> None:
    series = (IMAGE / "series").read_text(encoding="utf-8")
    for name in (
        "paperclip-zulip-bridge-liveness-catchup.patch",
        "paperclip-wakeup-reconciliation-coalescing.patch",
        "paperclip-privacy-suppression-placeholder-clear.patch",
        "paperclip-secret-redaction-boundaries.patch",
    ):
        assert f"{name} reporting-line" in series
        assert (IMAGE / name).is_file()


def test_privacy_suppression_is_distinct_from_task_control_auth() -> None:
    channels = _added(
        "paperclip-privacy-suppression-placeholder-clear.patch",
        "server/src/services/chat-channels.ts",
    )
    assert "chat_publication_suppressed_private_issue" in channels
    assert "chat.publication_suppressed_private" in channels
    assert "clearPublicWorkingPlaceholders" in channels
    assert 'markdown: "—"' in channels
    issues = _added(
        "paperclip-privacy-suppression-placeholder-clear.patch",
        "server/src/services/issues.ts",
    )
    assert "chat_destination_issue_private" in issues
    assert "Publication suppressed because task visibility is private" in issues


def test_wakeup_reconciliation_cancels_obsolete_and_preserves_chat_origin() -> None:
    helper = _added(
        "paperclip-wakeup-reconciliation-coalescing.patch",
        "server/src/services/heartbeat/wakeup-reconciliation.ts",
    )
    assert "deriveWakeupWaitReason" in helper
    assert "cancelObsoleteIssueWakeupsAndRuns" in helper
    assert "reconcileObsoleteQueuedWakeups" in helper
    issues = _added(
        "paperclip-wakeup-reconciliation-coalescing.patch",
        "server/src/services/issues.ts",
    )
    assert (
        'import { parseIssueExecutionState } from "./issue-execution-policy.js";'
        in issues
    )
    queue = _added(
        "paperclip-wakeup-reconciliation-coalescing.patch",
        "server/src/services/heartbeat/queue.ts",
    )
    assert "superseded_by_coalesced_wake" in queue
    assert "reconcileObsoleteQueuedWakeups(db, { cutoff })" in queue


def test_zulip_liveness_helpers_and_stream_boundary_in_node() -> None:
    node = shutil.which("node")
    assert node, "node binary required on PATH"
    receiver = _added(
        "paperclip-zulip-bridge-liveness-catchup.patch",
        "server/src/services/zulip/receiver.ts",
    )
    assert "ZULIP_POLL_TIMEOUT_MS = 105_000" in receiver
    assert "ZULIP_MAX_CATCH_UP_MESSAGES = 300" in receiver
    assert "ZULIP_MAX_CATCH_UP_AGE_MS = 24 * 60 * 60_000" in receiver
    assert "catchUpMissedMessages" in receiver
    start = receiver.index("export const ZULIP_POLL_TIMEOUT_MS")
    end = receiver.index("  return { ...state, pollStale };") + len(
        "  return { ...state, pollStale };\n}"
    )
    script = """
import assert from "node:assert/strict";
import { stripTypeScriptTypes } from "node:module";
const js = stripTypeScriptTypes(process.env.HELPER, { mode: "strip" })
  .replace(/export /g, "")
  .replaceAll("redactSensitiveText(", "(");
const { computeZulipReceiverHealth } = new Function(js + "; return { computeZulipReceiverHealth };")();
const now = Date.parse("2026-12-25T12:00:00Z");
const fresh = computeZulipReceiverHealth(
  { lastPollOkAt: "2026-12-25T11:58:00Z", consecutiveFailures: 0 },
  { status: "active", activatedAt: new Date(now - 600000), updatedAt: new Date(now - 600000) },
  now,
);
assert.equal(fresh.pollStale, false);
const stale = computeZulipReceiverHealth(
  { lastPollOkAt: "2026-12-25T11:55:00Z", consecutiveFailures: 2 },
  { status: "active", activatedAt: new Date(now - 600000), updatedAt: new Date(now - 600000) },
  now,
);
assert.equal(stale.pollStale, true);
"""
    subprocess.run(  # noqa: S603 -- runs local probe against patched TypeScript
        [node, "--input-type=module", "-e", script],
        env={**os.environ, "HELPER": receiver[start:end]},
        check=True,
        timeout=20,
    )


def test_paperclip_secret_redaction_covers_canaries_and_chunk_splits() -> None:
    redaction = _added(
        "paperclip-secret-redaction-boundaries.patch",
        "server/src/redaction.ts",
    )
    assert "PEM_PRIVATE_KEY_TEXT_RE" in redaction
    assert "AZURE_CONNSTR_SECRET_TEXT_RE" in redaction
    assert "DB_CONNSTR_PASSWORD_TEXT_RE" in redaction
    assert "VENDOR_API_KEY_TEXT_RE" in redaction
    assert "createStreamingSecretRedactor" in redaction
    heartbeat = _added(
        "paperclip-secret-redaction-boundaries.patch",
        "server/src/services/heartbeat.ts",
    )
    assert "run.secret_redacted" in heartbeat
    assert "streamingSecretRedactor" in heartbeat
    parts = _added(
        "paperclip-secret-redaction-boundaries.patch",
        "server/src/services/chat-publication-text-parts.ts",
    )
    assert "redactSensitiveText(" in parts
