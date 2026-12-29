"""Paperclip rows of the evidence check follow the reviewer's own read scope."""

from typing import Any

from control_plane.delivery import evidence, evidence_paperclip
from control_plane.delivery.evidence_forgejo import NO, UNKNOWN, YES
from tests.test_delivery_evidence import (
    COMPANY,
    OWNER,
    REVIEWER,
    TASK,
    FakePaperclip,
    agent,
    checker,
    one,
)

# Assigned to the reviewer, in project-1, outside the review task's tree.
ASSIGNED = {
    "/api/issues/CAM-31": {
        "id": "assigned-id",
        "identifier": "CAM-31",
        "companyId": COMPANY,
        "projectId": "project-1",
        "assigneeAgentId": REVIEWER,
        "ancestors": [],
    }
}


def check_as(
    record: dict[str, Any], ref: str, extra: dict[str, Any] | None = None
) -> evidence.Row:
    paperclip = FakePaperclip({f"/api/agents/{REVIEWER}": record, **(extra or {})})
    return checker(paperclip).row(evidence.Evidence(ref))


def test_the_review_task_and_tasks_assigned_to_the_reviewer_are_readable():
    assert one("paperclip:CAM-10").readable == YES
    assert one("paperclip:CAM-10/documents/packet").readable == YES
    assert check_as(agent(), "paperclip:CAM-31", ASSIGNED).readable == YES


def created_by_reviewer(origin_kind: str) -> dict[str, Any]:
    """CAM-30 is created by the reviewer and assigned to someone else."""
    issue = dict(FakePaperclip().paths["/api/issues/CAM-30"])
    issue.update(originKind=origin_kind, originId="some-key-id")
    return {"/api/issues/CAM-30": issue}


def test_an_issue_only_created_by_the_reviewer_is_not_readable():
    """Paperclip's task_bridge rule never looks at `createdByAgentId` (review 1325)."""
    row = one("paperclip:CAM-30")
    assert row.readable == NO
    assert "same key" in row.reason
    manual = created_by_reviewer("manual")
    assert check_as(agent(), "paperclip:CAM-30", manual).readable == NO


def test_an_issue_created_through_a_task_bridge_key_is_unknown():
    """The lead can't tell if `originId` is the key the reviewer uses now."""
    bridged = created_by_reviewer("task_bridge")
    row = check_as(agent(), "paperclip:CAM-30", bridged)
    assert row.readable == UNKNOWN
    assert "key the reviewer uses now" in row.reason
    row = check_as(agent(managed=False), "paperclip:CAM-30", bridged)
    assert row.readable == UNKNOWN
    assert "key scope" in row.reason


def test_the_review_task_counts_as_the_reviewers_before_it_is_assigned():
    """A lead runs the check before dispatch, which assigns the task."""
    unassigned = {**TASK, "assigneeAgentId": OWNER}
    paperclip = FakePaperclip({"/api/issues/CAM-10": unassigned})
    row = checker(paperclip).row(evidence.Evidence("paperclip:CAM-10/documents/packet"))
    assert row.readable == YES


def test_task_bridge_reviewer_cannot_read_an_unrelated_task():
    """Company membership alone isn't a read grant (GH #324, review on CAM-1259)."""
    for ref in ("paperclip:CAM-20", "paperclip:CAM-20/comments/c1"):
        row = one(ref)
        assert row.readable == NO
        assert "task_bridge" in row.reason
        assert "CAM-10" in row.reason
    assert one("paperclip:CAM-20/comments/c1").owner == OWNER
    assert one("paperclip:CAM-20/documents/out").readable == NO


def test_task_bridge_linked_document_is_unknown_but_linked_comment_is_not_readable():
    """The linked-task exception covers documents only, and depends on the image."""
    row = one("paperclip:CAM-1/documents/plan")
    assert row.readable == UNKNOWN
    assert "someone else made the link" in row.reason
    assert one("paperclip:CAM-1/comments/c2").readable == NO
    assert one("paperclip:CAM-1").readable == NO


def test_a_sibling_or_blocker_document_counts_as_linked():
    sibling = {"id": "sib", "identifier": "CAM-11", "companyId": COMPANY}
    paperclip = FakePaperclip(
        {
            "/api/issues/CAM-11": {**sibling, "parentId": "parent-id"},
            "/api/issues/sib/documents/d": {"key": "d"},
            "/api/issues/CAM-10": {**TASK, "blockedBy": [{"id": "other-id"}]},
        }
    )
    check = checker(paperclip)
    assert check.row(evidence.Evidence("paperclip:CAM-11/documents/d")).readable == (
        UNKNOWN
    )
    assert check.row(evidence.Evidence("paperclip:CAM-20/documents/out")).readable == (
        UNKNOWN
    )


def test_an_unknown_key_scope_is_unknown_and_says_why():
    row = check_as(agent(managed=False), "paperclip:CAM-20/comments/c1")
    assert row.readable == UNKNOWN
    assert "key scope" in row.reason
    assert check_as(agent(managed=False), "paperclip:CAM-10").readable == YES


def test_a_hidden_trust_preset_keeps_even_own_tasks_unknown():
    record = agent()
    del record["permissions"]
    row = check_as(record, "paperclip:CAM-10")
    assert row.readable == UNKNOWN
    assert "trust preset" in row.reason


def low_trust(**boundary: Any) -> dict[str, Any]:
    return agent(
        managed=False,
        permissions={
            "trustPreset": "low_trust_review",
            "authorizationPolicy": {
                "trustBoundary": {"mode": "low_trust_review", **boundary}
            },
        },
    )


def test_low_trust_review_reviewer_is_limited_to_its_boundary():
    record = low_trust(issueIds=["task-id"])
    assert check_as(record, "paperclip:CAM-10").readable == YES
    row = check_as(record, "paperclip:CAM-30")
    assert row.readable == NO
    assert "trust boundary" in row.reason
    by_project = low_trust(projectIds=["project-1"])
    assert check_as(by_project, "paperclip:CAM-31", ASSIGNED).readable == YES
    # Inside the boundary, but the key scope still decides: CAM-30 isn't assigned.
    assert check_as(by_project, "paperclip:CAM-30").readable == UNKNOWN
    by_root = low_trust(rootIssueId="parent-id")
    assert check_as(by_root, "paperclip:CAM-10").readable == YES
    assert check_as(by_root, "paperclip:CAM-30").readable == NO
    # Without the issue's ancestors the boundary can't be settled.
    assert check_as(by_root, "paperclip:CAM-20").readable == UNKNOWN


def test_low_trust_review_without_a_visible_boundary_is_unknown():
    record = agent(permissions={"trustPreset": "low_trust_review"})
    row = check_as(record, "paperclip:CAM-10")
    assert row.readable == UNKNOWN
    assert "trust boundary" in row.reason


def test_a_boundary_without_a_scope_is_unknown_not_everything():
    """Paperclip denies it with `missing_low_trust_boundary_scope` (review 1325)."""
    record = low_trust(companyId=COMPANY)
    row = check_as(record, "paperclip:CAM-10")
    assert row.readable == UNKNOWN
    assert "trust boundary" in row.reason


def test_a_review_preset_or_any_boundary_marks_the_reviewer_low_trust():
    """Paperclip also reads `reviewPreset.id` and treats any boundary as low trust."""
    preset = {"id": "low_trust_review"}
    boundary = {"trustBoundary": {"issueIds": ["task-id"]}}
    for permissions in (
        {"reviewPreset": preset},
        {"authorizationPolicy": {"reviewPreset": preset}},
    ):
        record = agent(permissions=permissions)
        assert evidence_paperclip.trust_of(record) == ("low_trust_review", None)
        assert check_as(record, "paperclip:CAM-10").readable == UNKNOWN
    record = agent(permissions={"authorizationPolicy": boundary})
    assert evidence_paperclip.trust_of(record)[0] == "low_trust_review"
    assert check_as(record, "paperclip:CAM-31", ASSIGNED).readable == NO
    standard = agent(permissions={"reviewPreset": {"id": "standard"}})
    assert evidence_paperclip.trust_of(standard) == ("standard", None)


def test_an_inactive_membership_is_unreadable():
    paperclip = FakePaperclip({f"/api/agents/{REVIEWER}": agent("suspended")})
    row = checker(paperclip).row(evidence.Evidence("paperclip:CAM-10"))
    assert row.readable == NO
    assert "suspended" in row.reason


def test_a_hidden_membership_is_unknown_never_unreadable():
    paperclip = FakePaperclip({f"/api/agents/{REVIEWER}": agent(None)})
    row = checker(paperclip).row(evidence.Evidence("paperclip:CAM-20/comments/c1"))
    assert row.readable == UNKNOWN
    assert row.owner == OWNER
