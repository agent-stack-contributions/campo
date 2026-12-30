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


@pytest.mark.parametrize("role", ["parent", "linked"])
def test_related_assignee_alone_never_allows_or_overrides(role: str) -> None:
    issue = {"parentId": "rel-1"} if role == "parent" else {"relatedWork": ["rel-1"]}
    only_related = ownership.evaluate(
        issue,
        POLICY,
        "engineer",
        related={
            "rel-1": {
                "id": "rel-1",
                "status": "in_progress",
                "assigneeAgentId": "elena",
            }
        },
    )
    assert only_related.status == ownership.UNCERTAIN
    assert only_related.reasons == ("ownership_unknown",)

    vs_candidate = ownership.evaluate(
        {**issue, "assigneeAgentId": "researcher"},
        POLICY,
        "engineer",
        related={
            "rel-1": {
                "id": "rel-1",
                "status": "in_progress",
                "assigneeAgentId": "elena",
            }
        },
    )
    assert vs_candidate.status == ownership.UNCERTAIN
    assert "conflicting_ownership" in vs_candidate.reasons

    other_active_claim = ownership.evaluate(
        {**issue, "projectId": "owned-project"},
        POLICY,
        "engineer",
        related={
            "rel-1": {
                "id": "rel-1",
                "status": "in_progress",
                "assigneeAgentId": "researcher",
            }
        },
    )
    assert other_active_claim.status == ownership.UNCERTAIN
    assert "conflicting_ownership" in other_active_claim.reasons


@pytest.mark.parametrize("blank", [None, "", "   ", {}, []])
def test_caller_repository_and_assignee_fill_blank_issue_fields(
    blank: object,
) -> None:
    repo_decision = ownership.evaluate(
        {"projectId": "owned-project", "repository": blank},
        POLICY,
        "engineer",
        repository="other/research",
    )
    assert repo_decision.status == ownership.UNCERTAIN
    assert "conflicting_ownership" in repo_decision.reasons

    assignee_decision = ownership.evaluate(
        {"assigneeAgentId": blank},
        POLICY,
        "engineer",
        assignee="operator",
    )
    assert assignee_decision.status == ownership.UNCERTAIN
    assert assignee_decision.reasons == ("operator_assignee_is_not_ownership",)


def test_parent_cycle_and_shared_ancestor_do_not_hit_walk_limit() -> None:
    cycle = {
        "a": {"id": "a", "parentId": "b", "projectId": "owned-project"},
        "b": {"id": "b", "parentId": "a"},
    }
    cycle_decision = ownership.check(
        lambda path: cycle[path.rsplit("/", 1)[1]],
        POLICY,
        {"parentId": "a"},
        "engineer",
    )
    assert cycle_decision.status == ownership.ALLOW

    from control_plane.ownership.evidence import MAX_PARENT_DEPTH

    shared: dict[str, dict[str, Any]] = {
        "root": {"id": "root", "projectId": "owned-project"},
        "short-0": {"id": "short-0", "parentId": "root"},
        "long-0": {"id": "long-0", "parentId": "long-1"},
    }
    for step in range(1, MAX_PARENT_DEPTH):
        shared[f"long-{step}"] = {"id": f"long-{step}", "parentId": f"long-{step + 1}"}
    shared[f"long-{MAX_PARENT_DEPTH}"] = {
        "id": f"long-{MAX_PARENT_DEPTH}",
        "parentId": "root",
    }
    shared_decision = ownership.check(
        lambda path: shared[path.rsplit("/", 1)[1]],
        POLICY,
        {"parentId": "short-0", "relatedWork": ["long-0"]},
        "engineer",
    )
    assert shared_decision.status == ownership.ALLOW

    reversed_check = ownership.check(
        lambda path: shared[path.rsplit("/", 1)[1]],
        POLICY,
        {"parentId": "long-0", "relatedWork": ["short-0"]},
        "engineer",
    )
    assert reversed_check.status == ownership.ALLOW

    reversed_eval = ownership.evaluate(
        {"parentId": "long-0", "relatedWork": ["short-0"]},
        POLICY,
        "engineer",
        related=shared,
    )
    assert reversed_eval.status == ownership.ALLOW


def test_whitespace_padded_linked_id_matches_check_and_evaluate() -> None:
    rows = {
        "research-1": {
            "id": "research-1",
            "status": "in_progress",
            "team": "research",
        }
    }
    calls: list[str] = []

    def api(path: str) -> dict[str, Any]:
        calls.append(path)
        return rows[path.rsplit("/", 1)[1]]

    decision = ownership.check(
        api,
        POLICY,
        {"projectId": "owned-project", "relatedWork": ["  research-1  "]},
        "engineer",
    )
    assert calls == ["/api/issues/research-1"]
    assert decision.status == ownership.UNCERTAIN
    assert "conflicting_ownership" in decision.reasons


def test_disabling_contextual_evidence_keeps_structured_fields_and_labels() -> None:
    policy = deepcopy(POLICY)
    policy["signals"] = [
        "parent_initiative",
        "linked_active_work",
        "repository_ownership",
        "assignee",
    ]
    assert (
        ownership.evaluate(
            {"projectId": "owned-project", "team": "research"}, policy, "engineer"
        ).status
        == ownership.UNCERTAIN
    )
    assert (
        ownership.evaluate(
            {"projectId": "owned-project", "remit": "research-program"},
            policy,
            "engineer",
        ).status
        == ownership.UNCERTAIN
    )
    assert (
        ownership.evaluate(
            {"labels": ["project:excluded-project"]}, policy, "engineer"
        ).status
        == ownership.EXCLUDED
    )
    assert (
        ownership.evaluate({"labels": ["team:research"]}, policy, "engineer").status
        == ownership.EXCLUDED
    )
    # Free-text prose mentions stay ignored when contextual_evidence is off.
    prose_only = ownership.evaluate(
        {
            "projectId": "owned-project",
            "body": "Research program: research-program-1",
        },
        policy,
        "engineer",
    )
    assert prose_only.status == ownership.ALLOW


@pytest.mark.parametrize("blank_id", ["", "   "])
def test_first_id_skips_blank_id_to_read_identifier(blank_id: str) -> None:
    calls: list[str] = []

    def api(path: str) -> dict[str, Any]:
        calls.append(path)
        return {"id": "research-1", "status": "in_progress", "team": "research"}

    decision = ownership.check(
        api,
        POLICY,
        {
            "projectId": "owned-project",
            "relatedWork": [{"issue": {"id": blank_id, "identifier": "research-1"}}],
        },
        "engineer",
    )
    assert calls == ["/api/issues/research-1"]
    assert decision.status == ownership.UNCERTAIN
    assert "conflicting_ownership" in decision.reasons
