"""The delivery tracker advertises the right landing path for its exact head."""

import pytest

from control_plane.delivery import landing, merge, reconcile
from tests.test_delivery import (
    HEAD,
    LEAD,
    NOW,
    OLD,
    FakeGitProvider,
    Paperclip,
    mk,
    pull,
    review,
)

GREEN = [{"context": "campo/check", "status": "success", "id": 1}]


def approved(head=HEAD):
    return review(commit=head, user={"login": "reviewer"})


def tick(desk, pr, rows, *, kind="export", **forge_options):
    mode = landing.Mode(kind, "work", (".forgejo/**", "requirements.lock"))
    target = mk(lead=LEAD, landing=mode)
    return reconcile.reconcile(
        FakeGitProvider([pr], rows, **({"statuses": GREEN} | forge_options)),
        desk,
        target,
        NOW,
    )


@pytest.mark.parametrize("kind", ["export", "merge"])
def test_approved_green_head_does_not_create_landing_work(kind):
    desk = Paperclip()
    for _ in range(2):
        assert tick(desk, pull(), [approved()], kind=kind) == {
            f"PR-6@{HEAD}": "approved"
        }
    assert set(desk.issues) == {"PR-6"}
    tracker = desk.one("PR-6")
    (note,) = desk.bodies(tracker["id"])
    if kind == "export":
        assert desk.labels[0]["name"] == landing.EXPORT
        assert tracker["labelIds"] == [desk.labels[0]["id"]]
        assert (
            f"./campo sandbox repo export work --ref campo=feature --expect campo={HEAD} --out "
            in note
        )
    else:
        assert "`campo-merge` lands it once `campo/check` is green" in note
        assert not desk.labels


def test_export_waits_for_the_exact_heads_check_and_keeps_other_labels():
    desk = Paperclip()
    tick(desk, pull(), [approved()], statuses=[])
    tracker = desk.one("PR-6")
    assert not desk.bodies(tracker["id"])
    tracker["labelIds"] = ["other"]
    tick(desk, pull(), [approved()])
    assert len(tracker["labelIds"]) == 2
    for _ in range(2):
        tick(desk, pull(head=OLD), [approved()], statuses=[])
    assert tracker["labelIds"] == ["other"]
    assert sum("superseded by" in note for note in desk.bodies(tracker["id"])) == 1
    tick(desk, pull(head=OLD), [approved(OLD)])
    assert len(tracker["labelIds"]) == 2
    assert (
        sum("sandbox repo export" in note for note in desk.bodies(tracker["id"])) == 2
    )


@pytest.mark.parametrize("kind", ["export", "merge"])
def test_owner_review_request_does_not_block_gated_paths_from_export(kind):
    desk = Paperclip()
    pr = pull(requested_reviewers=[{"login": "owner"}])
    files = [{"filename": "docs/old.txt", "previous_filename": "requirements.lock"}]
    facts = merge.Facts(pr, [approved()], GREEN, files, ("requirements.lock",))
    assert not merge.eligible(facts, repository=mk().slug, enabled=True).ok
    assert not merge.eligible(facts, repository=mk().slug, enabled=False).ok
    tick(desk, pr, facts.reviews, kind=kind, files=files)
    (note,) = desk.bodies(desk.one("PR-6")["id"])
    assert "requirements.lock" in note
    assert "sandbox repo export" in note


def test_export_still_honors_peer_requests_and_changes_requested():
    files = [{"filename": "requirements.lock"}]
    pr = pull(requested_reviewers=[{"login": "owner"}, {"login": "another-reviewer"}])
    desk = Paperclip()
    tick(desk, pr, [approved()], files=files)
    assert not desk.labels
    pr = pull(requested_reviewers=[{"login": "owner"}])
    tick(
        desk,
        pr,
        [approved(), review("REQUEST_CHANGES", user={"login": "owner"})],
        files=files,
    )
    assert not desk.labels
