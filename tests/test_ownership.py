"""Synthetic acceptance cases for initiative ownership."""

from copy import deepcopy
from typing import Any

import pytest

from control_plane import ownership

POLICY = {
    "team": "engineer",
    "teams": {
        "engineer": {
            "repositories": ["campo-team/campo", "example/repo"],
            "projects": ["owned-project"],
            "initiatives": ["owned-program"],
            "agent_ids": ["elena"],
        },
        "research": {
            "remits": ["research-program"],
            "repositories": ["other/research"],
            "projects": ["research-project"],
            "initiatives": ["research-program-1"],
            "agent_ids": ["researcher"],
        },
    },
    "excluded_projects": ["excluded-project"],
    "operator_ids": ["operator"],
}


def test_operator_assignment_does_not_override_another_team_program() -> None:
    decision = ownership.evaluate(
        {
            "assigneeAgentId": "operator",
            "body": "Research program: research-program-1",
        },
        POLICY,
        "engineer",
    )
    assert decision.status == ownership.EXCLUDED
    assert "other_team:research" in decision.reasons


def test_unassigned_duplicate_of_the_same_program_is_skipped() -> None:
    decision = ownership.evaluate(
        {"body": "Research program: research-program-1"}, POLICY, "engineer"
    )
    assert decision.status == ownership.EXCLUDED


def test_unrelated_defect_in_an_owned_workflow_remains_actionable() -> None:
    decision = ownership.evaluate(
        {"projectId": "owned-project", "assigneeAgentId": "operator"},
        POLICY,
        "engineer",
    )
    assert decision.status == ownership.ALLOW


def test_repository_ownership_is_an_independent_signal() -> None:
    assert (
        ownership.evaluate(
            {"repository": "campo-team/campo"}, POLICY, "engineer"
        ).status
        == ownership.ALLOW
    )
    assert (
        ownership.evaluate({"repository": "other/research"}, POLICY, "engineer").status
        == ownership.EXCLUDED
    )


def test_excluded_project_wins_over_misleading_assignment() -> None:
    decision = ownership.evaluate(
        {"projectId": "excluded-project", "assigneeAgentId": "elena"},
        POLICY,
        "engineer",
    )
    assert decision.status == ownership.EXCLUDED
    assert decision.reasons == ("excluded_project",)


def test_linked_active_work_carries_the_exclusion() -> None:
    decision = ownership.evaluate(
        {
            "projectId": "owned-project",
            "relatedWork": [{"issueId": "research-1"}],
        },
        POLICY,
        "engineer",
        related={
            "research-1": {
                "id": "research-1",
                "status": "in_progress",
                "team": "research",
            }
        },
    )
    assert decision.status != ownership.ALLOW
    assert "conflicting_ownership" in decision.reasons


def test_closed_linked_work_does_not_block_an_owned_defect() -> None:
    decision = ownership.evaluate(
        {"projectId": "owned-project", "relatedWork": ["research-1"]},
        POLICY,
        "engineer",
        related={
            "research-1": {"id": "research-1", "status": "done", "team": "research"}
        },
    )
    assert decision.status == ownership.ALLOW


def test_conflicting_context_is_uncertain_not_an_allow() -> None:
    decision = ownership.evaluate(
        {
            "repository": "campo-team/campo",
            "body": "Research program: research-program-1",
        },
        POLICY,
        "engineer",
    )
    assert decision.status == ownership.UNCERTAIN
    assert "conflicting_ownership" in decision.reasons


def test_missing_evidence_is_non_blocking_uncertainty() -> None:
    decision = ownership.evaluate({}, POLICY, "engineer")
    assert decision.status == ownership.UNCERTAIN
    assert decision.reasons == ("ownership_unknown",)


def test_check_fetches_parent_evidence_without_writing() -> None:
    calls: list[str] = []

    def api(path: str) -> dict[str, Any]:
        calls.append(path)
        return {
            "id": "parent-1",
            "status": "in_progress",
            "initiative": "research-program-1",
        }

    decision = ownership.check(
        api,
        POLICY,
        {"parentId": "parent-1", "projectId": "owned-project"},
        "engineer",
    )
    assert calls == ["/api/issues/parent-1"]
    assert decision.status != ownership.ALLOW


def test_private_explanation_does_not_copy_issue_text() -> None:
    decision = ownership.evaluate(
        {"body": "Research program: research-program-1"}, POLICY, "engineer"
    )
    assert "research-program-1" not in decision.private()
    assert "Research program" not in decision.private()


def test_ownership_is_opt_in() -> None:
    assert ownership.evaluate({}, None, "engineer").status == ownership.ALLOW


@pytest.mark.parametrize(
    "value",
    [
        {"teams": {}},
        {"teams": {"engineer": {}}, "signals": ["ticket_allowlist"]},
        {"teams": {"engineer": {}}, "unknown": True},
        {"teams": {"Engineer": {}, "engineer": {}}},
        {"teams": {"engineer": {}}, "team": "missing"},
    ],
)
def test_unsafe_policy_is_refused(value: dict[str, Any]) -> None:
    with pytest.raises(ValueError, match="ownership"):
        ownership.parse(value)


def test_parse_strips_team_keys() -> None:
    parsed = ownership.parse({"team": "engineer", "teams": {" engineer ": {}}})
    assert parsed is not None
    assert list(parsed["teams"]) == ["engineer"]


def test_disabled_linked_work_signal_does_not_fetch_or_use_it() -> None:
    policy = deepcopy(POLICY)
    policy["signals"] = [
        "parent_initiative",
        "repository_ownership",
        "contextual_evidence",
        "assignee",
    ]
    calls: list[str] = []

    def api(path: str) -> dict[str, Any]:
        calls.append(path)
        return {"id": "research-1", "team": "research"}

    decision = ownership.check(
        api,
        policy,
        {"projectId": "owned-project", "relatedWork": ["research-1"]},
        "engineer",
    )
    assert decision.status == ownership.ALLOW
    assert calls == []


def test_exclusion_survives_disabled_optional_signals() -> None:
    policy = deepcopy(POLICY)
    policy["signals"] = ["repository_ownership"]
    decision = ownership.evaluate(
        {
            "projectId": "excluded-project",
            "repository": "campo-team/campo",
            "assigneeAgentId": "operator",
        },
        policy,
        "engineer",
    )
    assert decision.status == ownership.EXCLUDED
    assert decision.reasons == ("excluded_project",)


def test_status_only_related_reference_is_resolved() -> None:
    calls: list[str] = []

    def api(path: str) -> dict[str, Any]:
        calls.append(path)
        return {"id": "research-1", "status": "in_progress", "team": "research"}

    decision = ownership.check(
        api,
        POLICY,
        {
            "projectId": "owned-project",
            "relatedWork": [{"issueId": "research-1", "status": "in_progress"}],
        },
        "engineer",
    )
    assert calls == ["/api/issues/research-1"]
    assert decision.status != ownership.ALLOW


def test_assignee_alone_is_not_ownership() -> None:
    decision = ownership.evaluate({"assigneeAgentId": "elena"}, POLICY, "engineer")
    assert decision.status == ownership.UNCERTAIN
    assert decision.reasons == ("ownership_unknown",)


def test_operator_assignee_alone_is_not_ownership() -> None:
    decision = ownership.evaluate({"assigneeAgentId": "operator"}, POLICY, "engineer")
    assert decision.status == ownership.UNCERTAIN
    assert decision.reasons == ("operator_assignee_is_not_ownership",)
    assert decision.evidence == ("operator",)


def test_unknown_explicit_team_fails_closed_despite_owned_repository() -> None:
    decision = ownership.evaluate(
        {
            "repository": "campo-team/campo",
            "team": "unconfigured-team",
        },
        POLICY,
        "engineer",
    )
    assert decision.status == ownership.UNCERTAIN
    assert decision.reasons == ("ownership_evidence_unavailable",)
