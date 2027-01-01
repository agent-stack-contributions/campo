"""Repository scope and compatibility with pre-scope delivery tasks."""

from control_plane.delivery import reconcile
from tests.test_delivery import HEAD, ROSTER, TARGET, Paperclip, pull, run


def test_equal_pull_numbers_and_heads_are_isolated_across_company_projects():
    desk = Paperclip()
    second = reconcile.Target("campo-team/other", "co", "other", "qa", roster=ROSTER)
    for target in (TARGET, second, TARGET, second):
        pr = pull()
        pr["head"]["repo"]["full_name"] = target.slug
        assert run(desk, [pr], [], target) == {f"PR-6@{HEAD}": "open"}
    assert len(desk.issues) == 4
    for target in (TARGET, second):
        tracker = desk.issues[f"{target.slug}:PR-6"]
        task = desk.issues[f"{target.slug}:PR-6@{HEAD}"]
        assert tracker["projectId"] == task["projectId"] == target.project_id
        assert task["parentId"] == tracker["id"]


def test_legacy_tracker_is_reused_without_its_key_on_reads():
    desk = Paperclip()
    legacy = desk(
        "/api/companies/co/issues",
        {
            "projectId": TARGET.project_id,
            "title": "Delivery PR #6: t",
            "description": f"Delivery tracker for pull request #6 of `{TARGET.slug}`.",
            "idempotencyKey": "PR-6",
            "status": "todo",
        },
    )
    assert run(desk, [pull()], []) == {f"PR-6@{HEAD}": "open"}
    assert len(desk.issues) == 2
    assert desk.issues[f"{TARGET.slug}:PR-6@{HEAD}"]["parentId"] == legacy["id"]


def test_primary_review_survives_key_change_without_a_second_task():
    desk = Paperclip()
    run(desk, [pull()], [])
    key = f"PR-6@{HEAD}"
    legacy = desk.issues.pop(f"{TARGET.slug}:{key}")
    legacy["idempotencyKey"] = key
    desk.issues[key] = legacy
    assert run(desk, [pull()], []) == {key: "open"}
    assert reconcile.wake(desk, TARGET, pull(), HEAD) == "open"
    assert len(desk.issues) == 2
