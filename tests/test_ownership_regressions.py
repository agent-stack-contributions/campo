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


def test_traversal_parent_id_is_skipped_without_api_call() -> None:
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
    assert decision.status == ownership.ALLOW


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
