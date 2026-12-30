"""Regression tests for initiative ownership edge cases."""

from copy import deepcopy
from typing import Any

import pytest

from control_plane import ownership
from tests.test_ownership import POLICY


def test_pool_role_is_not_a_claiming_team() -> None:
    owned = {"projectId": "owned-project"}
    assert ownership.evaluate(owned, POLICY, "qa").status == ownership.UNCERTAIN
    assert (
        ownership.evaluate(owned, POLICY, str(POLICY["team"])).status == ownership.ALLOW
    )


@pytest.mark.parametrize(
    "related_work",
    [
        {
            "outbound": [
                {
                    "id": "relation-1",
                    "issue": {"id": "research-1-uuid", "identifier": "research-1"},
                }
            ],
            "inbound": [],
        },
        {"nodes": [{"id": "relation-1", "issueId": "research-1"}]},
    ],
)
def test_nested_related_work_references_are_fetched(related_work: object) -> None:
    calls: list[str] = []

    def api(path: str) -> dict[str, Any]:
        calls.append(path)
        return {"id": "research-1", "status": "in_progress", "team": "research"}

    decision = ownership.check(
        api,
        POLICY,
        {"projectId": "owned-project", "relatedWork": related_work},
        "engineer",
    )
    assert calls == ["/api/issues/research-1"]
    assert decision.status != ownership.ALLOW


def test_partial_embedded_work_does_not_hide_the_fetched_exclusion() -> None:
    calls: list[str] = []

    def api(path: str) -> dict[str, Any]:
        calls.append(path)
        return {"id": "research-1", "status": "in_progress", "team": "research"}

    decision = ownership.check(
        api,
        POLICY,
        {
            "projectId": "owned-project",
            "relatedWork": [
                {"issue": {"id": "research-1", "projectId": "owned-project"}}
            ],
        },
        "engineer",
    )
    assert calls == ["/api/issues/research-1"]
    assert decision.status != ownership.ALLOW


def test_closed_linked_work_does_not_contribute_its_parents() -> None:
    rows = {
        "closed-1": {
            "id": "closed-1",
            "status": "closed",
            "parentId": "parent-1",
        },
        "parent-1": {
            "id": "parent-1",
            "status": "in_progress",
            "team": "research",
        },
    }
    calls: list[str] = []

    def api(path: str) -> dict[str, Any]:
        calls.append(path)
        return rows[path.rsplit("/", 1)[1]]

    decision = ownership.check(
        api,
        POLICY,
        {"projectId": "owned-project", "relatedWork": ["closed-1"]},
        "engineer",
    )
    assert decision.status == ownership.ALLOW
    assert calls == ["/api/issues/closed-1"]


def test_grandparent_initiative_is_fetched_and_checked() -> None:
    rows = {
        "parent-1": {
            "id": "parent-1",
            "parentId": "grandparent-1",
            "status": "in_progress",
        },
        "grandparent-1": {
            "id": "grandparent-1",
            "status": "in_progress",
            "team": "research",
        },
    }
    calls: list[str] = []

    def api(path: str) -> dict[str, Any]:
        calls.append(path)
        return rows[path.rsplit("/", 1)[1]]

    decision = ownership.check(
        api,
        POLICY,
        {"parentId": "parent-1", "projectId": "owned-project"},
        "engineer",
    )
    assert calls == ["/api/issues/parent-1", "/api/issues/grandparent-1"]
    assert decision.status == ownership.UNCERTAIN
    assert "conflicting_ownership" in decision.reasons


def test_parent_walk_has_a_bounded_depth_and_fails_uncertain() -> None:
    from control_plane.ownership.evidence import MAX_PARENT_DEPTH

    rows = {
        f"parent-{number}": {
            "id": f"parent-{number}",
            "parentId": f"parent-{number + 1}",
            "projectId": "owned-project",
        }
        for number in range(MAX_PARENT_DEPTH + 3)
    }
    rows[f"parent-{MAX_PARENT_DEPTH + 3}"] = {
        "id": f"parent-{MAX_PARENT_DEPTH + 3}",
        "team": "research",
    }
    calls: list[str] = []

    def api(path: str) -> dict[str, Any]:
        calls.append(path)
        return rows[path.rsplit("/", 1)[1]]

    decision = ownership.check(
        api,
        POLICY,
        {"parentId": "parent-0", "projectId": "owned-project"},
        "engineer",
    )
    assert len(calls) <= MAX_PARENT_DEPTH + 1
    assert decision.status == ownership.UNCERTAIN
    assert "ownership_evidence_unavailable" in decision.reasons


def test_prose_ownership_matching_requires_a_whole_word() -> None:
    policy: dict[str, Any] = deepcopy(POLICY)
    policy["teams"]["research"] = {"initiatives": ["research"]}
    unrelated = ownership.evaluate({"body": "A researcher defect"}, policy, "engineer")
    assert unrelated.reasons == ("ownership_unknown",)
    exact = ownership.evaluate({"body": "research"}, policy, "engineer")
    assert exact.status == ownership.EXCLUDED


def test_evaluate_truncated_parent_walk_with_owned_signal_is_uncertain() -> None:
    from control_plane.ownership.evidence import MAX_PARENT_DEPTH

    related = {
        f"parent-{number}": {
            "id": f"parent-{number}",
            "parentId": f"parent-{number + 1}",
        }
        for number in range(MAX_PARENT_DEPTH + 3)
    }
    decision = ownership.evaluate(
        {"parentId": "parent-0", "projectId": "owned-project"},
        POLICY,
        "engineer",
        related=related,
    )
    assert decision.status == ownership.UNCERTAIN
    assert "ownership_evidence_unavailable" in decision.reasons
    assert "parent_walk_limit" in decision.evidence


@pytest.mark.parametrize("role", ["parent", "linked"])
def test_parent_and_linked_prose_does_not_override_other_team_assignee(
    role: str,
) -> None:
    issue = (
        {"parentId": "rel-1", "assigneeAgentId": "researcher"}
        if role == "parent"
        else {"relatedWork": [{"issueId": "rel-1"}], "assigneeAgentId": "researcher"}
    )
    decision = ownership.evaluate(
        issue,
        POLICY,
        "engineer",
        related={
            "rel-1": {
                "id": "rel-1",
                "status": "in_progress",
                "body": "Initiative: owned-program",
            }
        },
    )
    assert decision.status == ownership.UNCERTAIN
    assert "conflicting_ownership" in decision.reasons


def test_nested_project_and_repository_objects_keep_slug_and_full_name() -> None:
    excluded = ownership.evaluate(
        {"project": {"id": "p-uuid", "slug": "excluded-project"}},
        POLICY,
        "engineer",
    )
    assert excluded.status == ownership.EXCLUDED
    assert excluded.reasons == ("excluded_project",)

    other_repo = ownership.evaluate(
        {"repository": {"id": "r-uuid", "full_name": "other/research"}},
        POLICY,
        "engineer",
    )
    assert other_repo.status == ownership.EXCLUDED
    assert "other_team:research" in other_repo.reasons

    owned_repo = ownership.evaluate(
        {"repository": {"id": "r-uuid", "full_name": "campo-team/campo"}},
        POLICY,
        "engineer",
    )
    assert owned_repo.status == ownership.ALLOW


@pytest.mark.parametrize(
    "bad_id",
    ["..companies", "..", "issue-1?secret=1", "issue%2F..", "issue\\1", "bad id"],
)
def test_invalid_related_identifiers_are_not_fetched_or_echoed(bad_id: str) -> None:
    calls: list[str] = []

    def api(path: str) -> dict[str, Any]:
        calls.append(path)
        return {"id": "unexpected"}

    decision = ownership.check(
        api,
        POLICY,
        {"projectId": "owned-project", "relatedWork": [{"issueId": bad_id}]},
        "engineer",
    )
    assert calls == []
    assert decision.status == ownership.UNCERTAIN
    assert "ownership_evidence_unavailable" in decision.reasons
    assert "invalid_reference" in decision.evidence
    assert bad_id not in decision.private()


def test_traversal_parent_id_fails_closed_without_api_call() -> None:
    calls: list[str] = []

    def api(path: str) -> dict[str, Any]:
        calls.append(path)
        return {"id": "unexpected"}

    decision = ownership.check(
        api,
        POLICY,
        {"projectId": "owned-project", "parentId": "../companies"},
        "engineer",
    )
    assert calls == []
    assert decision.status == ownership.UNCERTAIN
    assert "ownership_evidence_unavailable" in decision.reasons
    assert "invalid_reference" in decision.evidence
    assert "../companies" not in decision.private()


def test_external_url_and_repo_issue_refs_are_skipped_locally() -> None:
    calls: list[str] = []

    def api(path: str) -> dict[str, Any]:
        calls.append(path)
        return {"id": "unexpected"}

    decision = ownership.check(
        api,
        POLICY,
        {
            "projectId": "owned-project",
            "relatedWork": ["https://example.com/issues/1", "owner/repo#42"],
        },
        "engineer",
    )
    assert calls == []
    assert decision.status == ownership.ALLOW


def test_multi_endpoint_relation_checks_every_fetched_and_embedded_row() -> None:
    relation = {
        "sourceIssue": {"issueId": "a-owned", "projectId": "owned-project"},
        "targetIssue": {"issueId": "z-research", "projectId": "research-project"},
    }
    decision_fetched = ownership.evaluate(
        {"projectId": "owned-project", "relatedWork": [relation]},
        POLICY,
        "engineer",
        related={
            "a-owned": {
                "id": "a-owned",
                "status": "in_progress",
                "projectId": "owned-project",
            },
            "z-research": {
                "id": "z-research",
                "status": "in_progress",
                "team": "research",
            },
        },
    )
    assert decision_fetched.status == ownership.UNCERTAIN
    assert "conflicting_ownership" in decision_fetched.reasons

    decision_embedded = ownership.evaluate(
        {"projectId": "owned-project", "relatedWork": [relation]},
        POLICY,
        "engineer",
    )
    assert decision_embedded.status == ownership.UNCERTAIN
    assert "conflicting_ownership" in decision_embedded.reasons


def test_unconfigured_team_field_and_label_do_not_leak_into_private_log() -> None:
    raw_field = "untrusted-team-note\nline2"
    raw_label = "team:untrusted-label-xyz"
    decision = ownership.evaluate(
        {"team": raw_field, "labels": [raw_label]},
        POLICY,
        "engineer",
    )
    assert decision.status == ownership.UNCERTAIN
    assert decision.reasons == ("ownership_evidence_unavailable",)
    assert decision.evidence == ("team:unconfigured",)
    assert raw_field not in decision.private()
    assert raw_label not in decision.private()


def test_evaluate_respects_disabled_parent_and_linked_signals() -> None:
    from control_plane.ownership.evidence import MAX_PARENT_DEPTH

    no_linked = deepcopy(POLICY)
    no_linked["signals"] = [
        "parent_initiative",
        "repository_ownership",
        "contextual_evidence",
        "assignee",
    ]
    linked_decision = ownership.evaluate(
        {"projectId": "owned-project", "relatedWork": [{"issueId": "rel-1"}]},
        no_linked,
        "engineer",
        related={
            "rel-1": {
                "id": "rel-1",
                "status": "in_progress",
                "projectId": "excluded-project",
                "parentId": "par-1",
            },
            "par-1": {"id": "par-1", "team": "research"},
        },
    )
    assert linked_decision.status == ownership.ALLOW

    no_parent = deepcopy(POLICY)
    no_parent["signals"] = [
        "linked_active_work",
        "repository_ownership",
        "contextual_evidence",
        "assignee",
    ]
    deep_chain = {
        f"parent-{number}": {
            "id": f"parent-{number}",
            "parentId": f"parent-{number + 1}",
        }
        for number in range(MAX_PARENT_DEPTH + 3)
    }
    parent_decision = ownership.evaluate(
        {"projectId": "owned-project", "parentId": "parent-0"},
        no_parent,
        "engineer",
        related=deep_chain,
    )
    assert parent_decision.status == ownership.ALLOW


def test_unconfigured_assigned_to_text_does_not_leak_into_private_log() -> None:
    untrusted_note = "untrusted-user-note-xyz"
    decision = ownership.evaluate(
        {"assigneeAgentId": "operator", "assignedTo": untrusted_note},
        POLICY,
        "engineer",
    )
    assert decision.status == ownership.UNCERTAIN
    assert decision.reasons == ("operator_assignee_is_not_ownership",)
    assert decision.evidence == ("operator",)
    assert untrusted_note not in decision.private()


def test_other_team_direct_assignee_conflicts_while_current_team_does_not() -> None:
    owned_but_assigned_other = ownership.evaluate(
        {"projectId": "owned-project", "assigneeAgentId": "researcher"},
        POLICY,
        "engineer",
    )
    assert owned_but_assigned_other.status == ownership.UNCERTAIN
    assert "conflicting_ownership" in owned_but_assigned_other.reasons

    other_repo_assigned_current = ownership.evaluate(
        {"repository": "other/research", "assigneeAgentId": "elena"},
        POLICY,
        "engineer",
    )
    assert other_repo_assigned_current.status == ownership.EXCLUDED
    assert "other_team:research" in other_repo_assigned_current.reasons


def test_nested_parent_object_with_id_and_identifier_uses_shared_lookup_key() -> None:
    calls: list[str] = []

    def api(path: str) -> dict[str, Any]:
        calls.append(path)
        return {"id": "parent-uuid", "status": "in_progress", "team": "research"}

    decision = ownership.check(
        api,
        POLICY,
        {
            "projectId": "owned-project",
            "parentId": {"id": "parent-uuid", "identifier": "parent-1"},
        },
        "engineer",
    )
    assert calls == ["/api/issues/parent-1"]
    assert decision.status == ownership.UNCERTAIN
    assert "conflicting_ownership" in decision.reasons


def test_unconfigured_team_prose_line_does_not_override_verdicts() -> None:
    owned = ownership.evaluate(
        {"projectId": "owned-project", "body": "Team: random notes"},
        POLICY,
        "engineer",
    )
    assert owned.status == ownership.ALLOW

    other = ownership.evaluate(
        {"repository": "other/research", "body": "Team: random notes"},
        POLICY,
        "engineer",
    )
    assert other.status == ownership.EXCLUDED
    assert "other_team:research" in other.reasons
