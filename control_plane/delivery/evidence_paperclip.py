"""Whether a reviewer can open Paperclip evidence, judged from the reviewer's scope.

The lead's own successful read proves nothing about the reviewer. These rules follow
what Paperclip enforces for the reviewer's key and trust preset, as far as the
reviewer's agent record shows them. When the record doesn't show enough, the answer
is `unknown`, never `yes`.
"""

from dataclasses import dataclass
from typing import Any

from control_plane.delivery.evidence_forgejo import NO, UNKNOWN, YES

TASK_BRIDGE = "task_bridge"
LOW_TRUST = "low_trust_review"


def reviewer_scope(agent: dict[str, Any]) -> str:
    """`task_bridge` for a managed Hermes profile, else "" (the lead can't tell).

    A managed profile reads Paperclip through its `task_bridge` key. Any other
    agent's key scope isn't shown on its agent record.
    """
    config = agent.get("adapterConfig")
    managed = isinstance(config, dict) and config.get("managedProfile") is True
    return (
        TASK_BRIDGE if managed and agent.get("adapterType") == "hermes_gateway" else ""
    )


def _review_preset(record: dict[str, Any]) -> str:
    """The `id` of a `reviewPreset` object, or "" when there is none."""
    preset = record.get("reviewPreset")
    return str(preset.get("id") or "") if isinstance(preset, dict) else ""


def trust_of(agent: dict[str, Any]) -> tuple[str | None, dict[str, Any] | None]:
    """The reviewer's trust preset and boundary.

    This follows Paperclip's `resolveCoreTrustPreset` for the agent's own
    policy. Low trust comes from `trustPreset` or `reviewPreset` (an object whose
    `id` is `low_trust_review`), either at the top of `permissions` or inside
    `authorizationPolicy`, or from any `trustBoundary`. The preset is None when
    the lead can't see the agent's permissions.
    """
    permissions = agent.get("permissions")
    if not isinstance(permissions, dict):
        return None, None
    policy = permissions.get("authorizationPolicy")
    policy = policy if isinstance(policy, dict) else {}
    raw_boundary = policy.get("trustBoundary")
    if not isinstance(raw_boundary, dict):
        raw_boundary = permissions.get("trustBoundary")
    boundary = raw_boundary if isinstance(raw_boundary, dict) else None
    presets = (
        permissions.get("trustPreset"),
        _review_preset(permissions),
        policy.get("trustPreset"),
        _review_preset(policy),
    )
    if LOW_TRUST in presets or boundary is not None:
        return LOW_TRUST, boundary
    return str(next((p for p in presets if p), "standard")), None


def _ids(issue: dict[str, Any], key: str) -> set[str]:
    items = issue.get(key)
    if not isinstance(items, list):
        return set()
    return {str(item.get("id")) for item in items if isinstance(item, dict)}


def _parent(issue: dict[str, Any]) -> str:
    if issue.get("parentId"):
        return str(issue["parentId"])
    ancestors = issue.get("ancestors")
    if isinstance(ancestors, list) and ancestors and isinstance(ancestors[0], dict):
        return str(ancestors[0].get("id") or "")
    return ""


def in_boundary(boundary: dict[str, Any] | None, issue: dict[str, Any]) -> bool | None:
    """Whether a `low_trust_review` boundary covers the issue; None if unclear.

    Paperclip denies a low-trust agent whose boundary names no issue, project or
    root issue (`missing_low_trust_boundary_scope`), unless another policy, such
    as the project's, adds the scope. The lead can't see those other policies,
    so a boundary without a scope is unclear, not a boundary that covers
    everything.
    """
    if boundary is None:
        return None
    boundary_company = boundary.get("companyId")
    issue_company = issue.get("companyId")
    company_unclear = bool(boundary_company and not issue_company)
    if boundary_company and issue_company and boundary_company != issue_company:
        return False
    raw_issues = boundary.get("issueIds")
    raw_projects = boundary.get("projectIds")
    issue_ids = raw_issues if isinstance(raw_issues, list) else []
    project_ids = raw_projects if isinstance(raw_projects, list) else []
    root = boundary.get("rootIssueId")
    if not (issue_ids or project_ids or root):
        return None
    issue_id = issue.get("id")
    project_id = issue.get("projectId")
    if (issue_id is not None and issue_id in issue_ids) or (
        project_id is not None and project_id in project_ids
    ):
        return None if company_unclear else True
    if root:
        if root in (issue_id, _parent(issue)) or root in _ids(issue, "ancestors"):
            return None if company_unclear else True
        if not isinstance(issue.get("ancestors"), list):
            return None
    return False


def linked(task: dict[str, Any], issue: dict[str, Any]) -> bool:
    """Whether the issue is the task's parent, a sibling or a blocker."""
    raw_id = issue.get("id")
    if not raw_id:
        return False
    issue_id = str(raw_id)
    parent = _parent(task)
    if parent and issue_id == parent:
        return True
    if parent and _parent(issue) == parent:
        return True
    raw_blocked = task.get("blockedByIssueIds")
    blocked_ids = (
        {str(item) for item in raw_blocked if isinstance(item, str)}
        if isinstance(raw_blocked, list)
        else set()
    )
    return issue_id in (_ids(task, "blockedBy") | blocked_ids)


@dataclass(frozen=True)
class ReviewerScope:
    """What the lead can see of the reviewer's Paperclip read scope."""

    reviewer: str
    company: str
    membership: str
    key: str
    trust: str | None
    boundary: dict[str, Any] | None
    issue: dict[str, Any]

    @property
    def task(self) -> str:
        return str(self.issue.get("identifier") or self.issue["id"])

    @classmethod
    def from_records(
        cls, reviewer: str, agent: dict[str, Any], issue: dict[str, Any]
    ) -> "ReviewerScope":
        """Build it from the reviewer's agent record and the review task."""
        access = agent.get("access")
        membership = access.get("membership") if isinstance(access, dict) else None
        trust, boundary = trust_of(agent)
        return cls(
            reviewer=reviewer,
            company=str(agent.get("companyId", "")),
            # "" when the lead can't see the membership.
            membership=(
                str(membership.get("status") or "")
                if isinstance(membership, dict)
                else ""
            ),
            key=reviewer_scope(agent),
            trust=trust,
            boundary=boundary,
            issue=issue,
        )

    def access(self, issue: dict[str, Any], kind: str) -> tuple[str, str]:
        """Answer from the reviewer's own scope, never from the lead's.

        Company membership alone doesn't make a task readable. A managed Hermes
        profile reads through a `task_bridge` key. Paperclip
        (`issueMatchesTaskBridgeWriteBoundary`) lets that key open an issue only
        when the issue is assigned to the profile, or when the issue's `originKind`
        is `task_bridge` and its `originId` is the ID of the key in use. It never
        looks at who created the issue. Sending the review assigns the review task
        to the reviewer. A `low_trust_review` preset limits reads to its trust
        boundary.

        So the answer is `yes` only for the review task or an issue assigned to the
        reviewer, when nothing narrower applies. An issue the reviewer only created
        is `unknown` when its origin is `task_bridge`, because the lead can't tell
        whether `originId` is the reviewer's current key (a retry issues a new
        key). It is `no` otherwise. A scope the lead can't see gives `unknown`.
        """
        name = str(issue.get("identifier") or issue["id"])
        packet = f"attach a minimal packet to {self.task}"
        # Evaluate every limit so an unclear check never masks a definite `no`.
        checks = [
            *self._outer_limits(issue, name, packet),
            self._key_access(issue, kind, name, packet),
        ]
        for state, reason in checks:
            if state == NO:
                return NO, reason
        for state, reason in checks:
            if state == UNKNOWN:
                return UNKNOWN, reason
        return YES, ""

    def _key_access(
        self, issue: dict[str, Any], kind: str, name: str, packet: str
    ) -> tuple[str, str]:
        # Sending the review assigns the review task to the reviewer.
        own = (
            bool(issue.get("id")) and issue.get("id") == self.issue.get("id")
        ) or issue.get("assigneeAgentId") == self.reviewer
        if own:
            if self.trust is None:
                return UNKNOWN, "the lead can't see the reviewer's trust preset"
            return YES, ""
        if self.key != TASK_BRIDGE:
            return UNKNOWN, (
                "the lead can't see the reviewer's key scope; a `task_bridge` key "
                f"can't read {name}"
            )
        if (
            issue.get("createdByAgentId") == self.reviewer
            and issue.get("originKind") == TASK_BRIDGE
        ):
            return UNKNOWN, (
                f"the reviewer created {name} through a `task_bridge` key; the lead "
                "can't tell if it is the key the reviewer uses now"
            )
        if kind == "documents" and linked(self.issue, issue):
            return UNKNOWN, (
                f"{name} is linked to {self.task}; a `task_bridge` key reads its "
                "documents only with the reporting-line image and when someone "
                "else made the link"
            )
        return NO, (
            f"a `task_bridge` key reads only issues assigned to the reviewer or "
            f"made through that same key, not {name}; {packet}"
        )

    def _outer_limits(
        self, issue: dict[str, Any], name: str, packet: str
    ) -> list[tuple[str, str]]:
        """Company, membership and trust boundary verdicts (any `no` wins)."""
        results: list[tuple[str, str]] = []
        issue_company = str(issue.get("companyId") or "")
        if not self.company or not issue_company:
            results.append((UNKNOWN, "the lead can't confirm the issue's company"))
        elif issue_company != self.company:
            results.append((NO, f"{name} is in another company; {packet}"))
        if not self.membership:
            results.append(
                (UNKNOWN, "the lead can't see the reviewer's company membership")
            )
        elif self.membership != "active":
            results.append(
                (NO, f"the reviewer's company membership is `{self.membership}`")
            )
        if self.trust == LOW_TRUST:
            inside = in_boundary(self.boundary, issue)
            if inside is False:
                results.append(
                    (NO, f"{name} is outside the reviewer's trust boundary; {packet}")
                )
            elif inside is None:
                results.append(
                    (UNKNOWN, "the lead can't tell if the trust boundary covers it")
                )
        return results
