"""Executable Wave 1 tests for reassignment scoping and coalesced retry merge order."""

from __future__ import annotations

from tests.test_wave1_paperclip_reliability import extract_added_file, run_node


def test_coalesced_retry_merge_order_newest_wins_in_node() -> None:
    policy_ts = extract_added_file(
        "paperclip-wakeup-reconciliation-coalescing.patch",
        "server/src/services/heartbeat/wakeup-reconciliation-policy.ts",
    )
    script = """
const p = await import(urls["policy.ts"]);
const target = {
  createdAt: "2026-12-26T10:03:00Z",
  contextSnapshot: {
    completedChildIssueId: "c3",
    commentId: "cmt-newest",
    wakeReason: "issue_children_completed",
    note: "target",
  },
};
const olderRetry = {
  createdAt: "2026-12-26T10:01:00Z",
  contextSnapshot: {
    completedChildIssueId: "c1",
    commentId: "cmt-old",
    wakeReason: "retry_old",
    note: "old",
  },
};
const midRetry = {
  createdAt: "2026-12-26T10:02:00Z",
  contextSnapshot: {
    completedChildIssueId: "c2",
    commentId: "cmt-mid",
    wakeReason: "retry_new",
    note: "mid",
  },
};
// Incoming omits commentId and completedChildIssueId so the newer target wins.
const incomingWithoutSingular = {
  wakeReason: "issue_commented",
  note: "newest",
};
const merged = p.mergeCoalescedTargetWithRetries(
  target,
  [midRetry, olderRetry],
  incomingWithoutSingular,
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
    assert res["merged"]["commentId"] == "cmt-newest"
    assert res["merged"]["completedChildIssueId"] == "c3"
    assert res["merged"]["completedChildIssueIds"] == ["c1", "c2", "c3"]
    assert res["merged"]["coalescedWakeReasons"] == [
        "retry_old",
        "retry_new",
        "issue_children_completed",
        "issue_commented",
    ]


def test_reassignment_preserves_non_assignee_wakes_in_node() -> None:
    policy_ts = extract_added_file(
        "paperclip-wakeup-reconciliation-coalescing.patch",
        "server/src/services/heartbeat/wakeup-reconciliation-policy.ts",
    )
    script = """
const p = await import(urls["policy.ts"]);
const now = new Date("2026-12-26T10:00:00Z");
return {
  cancelOldAssignment: p.shouldCancelWakeupOnReconciliation({
    reasonCode: "reassigned", requestedAt: now, source: "assignment", reason: "issue_assigned", agentId: "old-1", preservedAgentIds: ["new-2"],
  }),
  keepCommentMention: p.shouldCancelWakeupOnReconciliation({
    reasonCode: "reassigned", requestedAt: now, source: "automation", reason: "issue_comment_mentioned", agentId: "eng-3", preservedAgentIds: ["new-2"],
  }),
  keepComment: p.shouldCancelWakeupOnReconciliation({
    reasonCode: "reassigned", requestedAt: now, source: "automation", reason: "issue_commented", agentId: "eng-3", preservedAgentIds: ["new-2"],
  }),
  keepInteraction: p.shouldCancelWakeupOnReconciliation({
    reasonCode: "reassigned", requestedAt: now, source: "automation", reason: "issue_interaction_resolved", agentId: "eng-3", preservedAgentIds: ["new-2"],
  }),
  keepOnDemand: p.shouldCancelWakeupOnReconciliation({
    reasonCode: "reassigned", requestedAt: now, source: "on_demand", reason: "manual", agentId: "eng-3", preservedAgentIds: ["new-2"],
  }),
  keepChatCompletion: p.shouldCancelWakeupOnReconciliation({
    reasonCode: "reassigned", requestedAt: now, source: "assignment", reason: "issue_assigned", idempotencyKey: "chat-completion:1", agentId: "eng-3", preservedAgentIds: ["new-2"],
  }),
  keepBusyRetryRun: p.shouldCancelRunOnReconciliation({
    reasonCode: "reassigned", createdAt: now, invocationSource: "assignment", contextSnapshot: { wakeReason: "issue_assigned", nonAssigneeWorkspaceBusyRetry: true }, agentId: "eng-3", preservedAgentIds: ["new-2"],
  }),
  keepChatRun: p.shouldCancelRunOnReconciliation({
    reasonCode: "reassigned", createdAt: now, invocationSource: "assignment", linkedWakeIdempotencyKeys: ["chat-completion:1"], agentId: "eng-3", preservedAgentIds: ["new-2"],
  }),
  cancelOldAssignmentRun: p.shouldCancelRunOnReconciliation({
    reasonCode: "reassigned", createdAt: now, invocationSource: "assignment", contextSnapshot: { wakeReason: "issue_assigned" }, agentId: "old-1", preservedAgentIds: ["new-2"],
  }),
};
"""
    res = run_node(script, {"policy.ts": policy_ts})
    assert res == {
        "cancelOldAssignment": True,
        "keepCommentMention": False,
        "keepComment": False,
        "keepInteraction": False,
        "keepOnDemand": False,
        "keepChatCompletion": False,
        "keepBusyRetryRun": False,
        "keepChatRun": False,
        "cancelOldAssignmentRun": True,
    }
