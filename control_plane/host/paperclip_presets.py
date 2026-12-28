"""Define which Paperclip tools each host profile role may use."""

_READONLY_TOOLS: tuple[str, ...] = (
    "paperclipMe",
    "paperclipInboxLite",
    "paperclipListAgents",
    "paperclipGetAgent",
    "paperclipListIssues",
    "paperclipGetIssue",
    "paperclipListComments",
    "paperclipGetComment",
    "paperclipListProjects",
    "paperclipGetProject",
    "paperclipListGoals",
    "paperclipGetGoal",
    "paperclipListDocuments",
    "paperclipGetDocument",
    "paperclipListApprovals",
    "paperclipGetApproval",
)

_ENGINEER_TOOLS: tuple[str, ...] = (
    *_READONLY_TOOLS,
    "paperclipCheckoutIssue",
    "paperclipReleaseIssue",
    "paperclipUpdateIssue",
    "paperclipAddComment",
    "paperclipAskUserQuestions",
    "paperclipRequestConfirmation",
    "paperclipUpsertIssueDocument",
)

# Hermes gives `tools.include` full precedence over `tools.exclude` (verified in
# `tools/mcp_tool_registration.py` on the pinned image), so every role uses an
# explicit allowlist instead of a denylist. All presets intentionally omit
# `paperclipApiRequest` (arbitrary `/api` calls) and `paperclipApprovalDecision`
# (approving governance gates) so agents cannot bypass role boundaries or
# self-approve budgets, permissions, or security changes. Unknown roles fail
# closed to `readonly`. Retest against `@paperclipai/mcp-server` tool names
# before bumping `CAMPO_PAPERCLIP_IMAGE`.
PAPERCLIP_TOOL_PRESETS: dict[str, tuple[str, ...]] = {
    "readonly": _READONLY_TOOLS,
    "engineer": _ENGINEER_TOOLS,
    # Reviewers need a user decision when evidence cannot settle a handoff.
    # Routine feedback belongs in comments to avoid unnecessary user prompts.
    # Retest reviewer, qa and usability-reviewer grants and readonly exclusion
    # (including unknown roles) before changing this default.
    "reviewer": (
        *_READONLY_TOOLS,
        "paperclipAskUserQuestions",
        "paperclipAddComment",
        "paperclipUpdateIssue",
        "paperclipAddApprovalComment",
        "paperclipListIssueApprovals",
    ),
    "secretary": (
        *_READONLY_TOOLS,
        "paperclipAddComment",
        "paperclipUpsertIssueDocument",
        "paperclipSuggestTasks",
        "paperclipAskUserQuestions",
    ),
    "lead": (
        *_ENGINEER_TOOLS,
        "paperclipCreateIssue",
        "paperclipSuggestTasks",
        "paperclipCreateApproval",
        "paperclipLinkIssueApproval",
        "paperclipUnlinkIssueApproval",
        "paperclipAddApprovalComment",
        "paperclipListIssueApprovals",
    ),
}

# Standard Campo role names map to the matching least-privilege preset so
# profiles using `engineering`, `architecture`, `designer`, `usability-reviewer`,
# or `qa` do not silently fall back to `readonly`. Unknown roles still fail closed.
ROLE_TOOL_PRESET_ALIASES: dict[str, str] = {
    "engineering": "engineer",
    "architecture": "engineer",
    "designer": "engineer",
    "usability-reviewer": "reviewer",
    "qa": "reviewer",
}
