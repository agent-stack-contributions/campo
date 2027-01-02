"""Paperclip rows of the evidence check follow the reviewer's own read scope."""

import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from control_plane.delivery import evidence, evidence_paperclip
from control_plane.delivery.evidence_forgejo import NO, UNKNOWN, YES
from tests.test_delivery_evidence import (
    BASELINE,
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


def test_parent_links_only_are_reported_as_unknown_for_explicit_reference():
    # The parent description names the document, but the child has no copy.
    parent = dict(FakePaperclip().paths["/api/issues/CAM-1"])
    parent["description"] = "Evidence: paperclip:CAM-1/documents/plan"
    paperclip = FakePaperclip({"/api/issues/CAM-1": parent})
    ref = "paperclip:CAM-1/documents/plan"
    row = checker(paperclip).row(evidence.Evidence(ref))
    assert row.readable == UNKNOWN
    assert "linked to CAM-10" in row.reason
    report = evidence.check(
        checker(paperclip), evidence.VERIFY, [evidence.Evidence(ref)]
    )
    assert report.dispatch
    assert report.preliminary


def test_child_with_directly_attached_evidence_is_readable():
    ref = "paperclip:CAM-10/documents/packet"
    assert one(ref).readable == YES
    report = evidence.check(checker(), evidence.VERIFY, [evidence.Evidence(ref)])
    assert report.dispatch
    assert not report.preliminary


def test_cross_project_child_keeps_linked_document_limit():
    child = {
        "id": "child-other-project",
        "identifier": "CAM-32",
        "companyId": COMPANY,
        "projectId": "project-2",
        "parentId": "parent-id",
        "assigneeAgentId": OWNER,
        "ancestors": [{"id": "parent-id", "identifier": "CAM-1"}],
    }
    paperclip = FakePaperclip(
        {
            "/api/issues/CAM-10": {**TASK, "projectId": "project-1"},
            "/api/issues/CAM-32": child,
            "/api/issues/child-other-project/documents/packet": {
                "key": "packet",
                "createdByAgentId": OWNER,
            },
        }
    )
    check = checker(paperclip)
    issue_row = check.row(evidence.Evidence("paperclip:CAM-32"))
    document_row = check.row(evidence.Evidence("paperclip:CAM-32/documents/packet"))
    assert issue_row.readable == NO
    assert document_row.readable == UNKNOWN
    assert "linked to CAM-10" in document_row.reason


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
    unrelated = checker(paperclip).row(
        evidence.Evidence("paperclip:CAM-20/comments/c1")
    )
    assert unrelated.readable == NO
    assert unrelated.owner == OWNER
    own = checker(paperclip).row(evidence.Evidence("paperclip:CAM-10"))
    assert own.readable == UNKNOWN
    assert "membership" in own.reason


def test_unclear_outer_limits_never_mask_a_definite_no():
    no_company = {**agent(), "companyId": ""}
    assert check_as(no_company, "paperclip:CAM-20").readable == NO
    assert check_as(no_company, "paperclip:CAM-10").readable == UNKNOWN
    suspended_no_company = {**agent("suspended"), "companyId": ""}
    row = check_as(suspended_no_company, "paperclip:CAM-10")
    assert row.readable == NO
    assert "suspended" in row.reason
    low_no_company = {**low_trust(issueIds=["task-id"]), "companyId": ""}
    assert check_as(low_no_company, "paperclip:CAM-30").readable == NO
    assert check_as(low_no_company, "paperclip:CAM-10").readable == UNKNOWN
    unclear_boundary = agent(permissions={"trustPreset": "low_trust_review"})
    assert check_as(unclear_boundary, "paperclip:CAM-20").readable == NO
    assert check_as(unclear_boundary, "paperclip:CAM-10").readable == UNKNOWN


def test_in_boundary_treats_missing_issue_company_as_unclear():
    boundary = {"companyId": COMPANY, "issueIds": ["task-id"]}
    inside_missing = {"id": "task-id", "companyId": ""}
    outside_missing = {"id": "other-id", "companyId": ""}
    assert evidence_paperclip.in_boundary(boundary, inside_missing) is None
    assert evidence_paperclip.in_boundary(boundary, outside_missing) is False


def test_top_level_permissions_trust_boundary_and_missing_company_id():
    top_boundary = agent(permissions={"trustBoundary": {"issueIds": ["task-id"]}})
    assert evidence_paperclip.trust_of(top_boundary)[0] == "low_trust_review"
    assert check_as(top_boundary, "paperclip:CAM-31", ASSIGNED).readable == NO
    no_company = {**agent(), "companyId": ""}
    row = check_as(no_company, "paperclip:CAM-10")
    assert row.readable == UNKNOWN
    assert "company" in row.reason


def test_campo_delivery_cli_help_and_unknown_subcommand():
    cli = str(Path(__file__).resolve().parent.parent / "campo")
    ok = subprocess.run(  # noqa: S603 -- fixed interpreter and repo CLI
        [sys.executable, cli, "delivery", "--help"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert ok.returncode == 0
    assert "evidence-check" in ok.stdout
    bad = subprocess.run(  # noqa: S603 -- fixed interpreter and repo CLI
        [sys.executable, cli, "delivery", "unknown"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert bad.returncode == 2


@pytest.mark.parametrize(
    "bad",
    ["", "   ", {"ref": None}, {"ref": 123}, {"ref": "  "}, {"ref": "r", "owner": 123}],
)
def test_evidence_from_rejects_empty_and_non_string_fields(bad):
    with pytest.raises(ValueError, match="must be a"):
        evidence.evidence_from([bad])


def test_null_owner_becomes_empty_and_empty_ref_flag_exits_two(monkeypatch, capsys):
    assert evidence.evidence_from([{"ref": BASELINE, "owner": None}]) == [
        evidence.Evidence(BASELINE, "", ())
    ]
    monkeypatch.setattr(evidence, "paperclip_from_env", FakePaperclip)
    assert (
        evidence.main(
            [
                "--reviewer",
                REVIEWER,
                "--task",
                "CAM-10",
                "--mode",
                "verify",
                "--ref",
                "",
            ]
        )
        == 2
    )
    assert "non-empty string" in capsys.readouterr().err


def test_paperclip_403_reports_unknown_not_missing():
    pc = FakePaperclip(
        {
            "/api/issues/CAM-99": 403,
            "/api/issues/other-id/comments/c9": 403,
            "/api/issues/other-id/documents/d9": 403,
            "/api/issues/task-id/documents/d9": 403,
            "/api/issues/other-id/comments/c10": 500,
            "/api/issues/task-id/documents/d10": 500,
        }
    )
    c = evidence.Checker(paperclip=pc, forgejo=None, reviewer=REVIEWER, task="CAM-10")
    issue_row = c.row(evidence.Evidence("paperclip:CAM-99"))
    assert issue_row.readable == UNKNOWN
    assert "403" in issue_row.reason
    assert "doesn't exist" not in issue_row.reason
    for ref in (
        "paperclip:CAM-20/comments/c9",
        "paperclip:CAM-20/documents/d9",
        "paperclip:CAM-20/comments/c10",
    ):
        row = c.row(evidence.Evidence(ref))
        assert row.readable == NO
        assert "task_bridge" in row.reason
    own_403 = c.row(evidence.Evidence("paperclip:CAM-10/documents/d9"))
    assert own_403.readable == UNKNOWN
    assert "403" in own_403.reason
    assert "doesn't exist" not in own_403.reason
    own_500 = c.row(evidence.Evidence("paperclip:CAM-10/documents/d10"))
    assert own_500.readable == UNKNOWN
    assert "didn't answer" in own_500.reason
