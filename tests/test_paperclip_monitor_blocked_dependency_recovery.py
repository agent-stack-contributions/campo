"""Unit tests for the Paperclip blocked-dependency monitor recovery patch."""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
IMAGE = ROOT / "components/orchestration/paperclip/image"
PATCH_NAME = "paperclip-monitor-blocked-dependency-recovery.patch"
PATCH_PATH = IMAGE / PATCH_NAME
SERIES_PATH = IMAGE / "series"


def _patch_section(file_path: str) -> str:
    patch = PATCH_PATH.read_text(encoding="utf-8")
    return patch.split(f"+++ b/{file_path}\n", 1)[1].split("diff --git ", 1)[0]


def test_patch_is_final_reporting_line_entry_in_series() -> None:
    lines = [
        line.strip()
        for line in SERIES_PATH.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]
    assert lines[-1] == f"{PATCH_NAME} reporting-line"


def test_patch_touches_expected_paperclip_files() -> None:
    touched = [
        line.split(" b/", 1)[1]
        for line in PATCH_PATH.read_text(encoding="utf-8").splitlines()
        if line.startswith("diff --git ")
    ]
    assert touched == [
        "server/src/__tests__/monitor-blocked-dependency-recovery.test.ts",
        "server/src/services/execution-wait.ts",
        "server/src/services/heartbeat-run-summary.ts",
        "server/src/services/heartbeat/queue.ts",
        "server/src/services/heartbeat/run-completion.ts",
        "server/src/services/heartbeat/scheduling.ts",
        "server/src/services/issues.ts",
    ]


def test_queue_and_execution_wait_admit_verified_monitor_recovery() -> None:
    queue = _patch_section("server/src/services/heartbeat/queue.ts")
    assert "allowsDependencyBlockedTriageWake" in queue
    assert "issue_monitor_due" in queue
    assert "monitorNextCheckAt" in queue
    assert "issue_monitor_recovery" in queue
    assert 'recoveryIntent === "status_only"' in queue

    wait = _patch_section("server/src/services/execution-wait.ts")
    assert "originalReason" in wait


def test_scheduling_and_summary_escalate_skipped_wake_and_check_provenance() -> None:
    scheduling = _patch_section("server/src/services/heartbeat/scheduling.ts")
    assert "issue.monitor_recovery_wake_skipped" in scheduling
    assert "issue.monitor_escalated_to_board" in scheduling

    summary = _patch_section("server/src/services/heartbeat-run-summary.ts")
    assert "isMonitorRecoveryWakeContext" in summary
    assert 'source === "issue.monitor.recovery"' in summary
    assert 'context.recoveryIntent === "status_only"' in summary

    completion = _patch_section("server/src/services/heartbeat/run-completion.ts")
    assert "isMonitorRecoveryWakeContext(livenessRun.contextSnapshot)" in completion

    issues = _patch_section("server/src/services/issues.ts")
    assert "isMonitorRecoveryWakeContext(snapshot)" in issues
    assert "issue-monitor-recovery:${issueId}:%" in issues
    assert "agentWakeupRequests.reason" in issues


def test_patch_includes_embedded_postgres_wakeup_and_chat_origin_tests() -> None:
    tests = _patch_section(
        "server/src/__tests__/monitor-blocked-dependency-recovery.test.ts"
    )
    assert "heartbeatService(db)" in tests
    assert "hb.wakeup(" in tests
    assert "resolveChatOriginPublicationBindings(" in tests
    assert "rejected-no-intent" in tests
    assert "rejected-no-next-check" in tests
    assert "missing-intent" in tests
