"""The delivery tracker advertises the right landing path for its exact head."""

import pytest

from control_plane.delivery import board, heads, landing, merge, reconcile, states
from tests.test_delivery import (
    AGENT,
    HEAD,
    LEAD,
    NOW,
    OLD,
    OTHER,
    TARGET,
    FakeGitProvider,
    Paperclip,
    mk,
    pull,
    review,
    run,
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
    assert set(desk.issues) == {"campo-team/campo:PR-6"}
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


def test_newer_approval_from_same_reviewer_supersedes_change_request_on_head():
    """CAM-603: collapse live verdicts per reviewer on the same head commit."""
    pr = pull()
    same_reviewer = {"login": "pc-11111111222243338444555555555555"}
    reviews_approved_last = [
        review(
            "REQUEST_CHANGES",
            id=10,
            submitted_at="2026-12-21T03:43:06Z",
            user=same_reviewer,
        ),
        review(
            "APPROVED",
            id=11,
            submitted_at="2026-12-21T03:52:01Z",
            user=same_reviewer,
        ),
    ]
    assert merge.ready(
        merge.Facts(pr, reviews_approved_last, GREEN, []), repository=mk().slug
    ).ok

    # Reversing the order must still block the merge.
    reviews_changes_last = [
        review(
            "APPROVED",
            id=10,
            submitted_at="2026-12-21T03:43:06Z",
            user=same_reviewer,
        ),
        review(
            "REQUEST_CHANGES",
            id=11,
            submitted_at="2026-12-21T03:52:01Z",
            user=same_reviewer,
        ),
    ]
    assert not merge.ready(
        merge.Facts(pr, reviews_changes_last, GREEN, []), repository=mk().slug
    ).ok

    # A separate reviewer asking for changes still blocks the merge.
    different_reviewer = [
        review(
            "APPROVED",
            id=11,
            submitted_at="2026-12-21T03:52:01Z",
            user=same_reviewer,
        ),
        review(
            "REQUEST_CHANGES",
            id=12,
            submitted_at="2026-12-21T03:50:00Z",
            user={"login": "pc-aaaaaaaa222243338444555555555555"},
        ),
    ]
    assert not merge.ready(
        merge.Facts(pr, different_reviewer, GREEN, []), repository=mk().slug
    ).ok


def test_inactive_requested_reviewer_does_not_block_once_active_approval_stands():
    """CAM-601: paused/terminated reviewers cannot deadlock an approved PR."""
    paused_id = "3c269598-6dc0-429d-b73a-973b44403ac9"
    paused_login = f"pc-{paused_id.replace('-', '')}"
    inactive = board.inactive_logins(
        lambda path: [
            {"id": paused_id, "status": "paused", "lifecycleState": "paused"}
        ],
        "co",
    )
    assert inactive == frozenset({paused_login})

    pr = pull(requested_reviewers=[{"login": paused_login}])
    # With an active independent approval standing, paused reviewer does not block.
    assert merge.ready(
        merge.Facts(pr, [approved()], GREEN, [], inactive_reviewers=inactive),
        repository=mk().slug,
    ).ok
    # A paused approver alone does not satisfy the active independent approval gate.
    paused_approval = review(commit=HEAD, user={"login": paused_login})
    assert not merge.ready(
        merge.Facts(pr, [paused_approval], GREEN, [], inactive_reviewers=inactive),
        repository=mk().slug,
    ).ok
    # Without an active independent approval, merge stays blocked.
    assert not merge.ready(
        merge.Facts(pr, [], GREEN, [], inactive_reviewers=inactive),
        repository=mk().slug,
    ).ok


def test_defers_reassignment_when_live_runs_read_fails_then_recovers():
    """CAM-587: treat a failed /live-runs call as unknown rather than idle."""
    author_login = f"pc-{OTHER.replace('-', '')}"
    desk = Paperclip()
    pr = pull(user={"login": author_login})
    assert run(desk, [pr], []) == {f"PR-6@{HEAD}": "open"}
    tracker = desk.one("PR-6")
    tracker["assigneeAgentId"] = AGENT

    class FailingLiveRunsPaperclip:
        def __call__(self, path, body=None, method=None):
            if path.split("?")[0].endswith("/live-runs"):
                raise RuntimeError("paperclip unreachable")
            return desk(path, body, method)

    verdict_rows = [review("REQUEST_CHANGES", id=7, user={"login": "reviewer"})]
    assert run(FailingLiveRunsPaperclip(), [pr], verdict_rows) == {
        f"PR-6@{HEAD}": "deferred"
    }
    assert tracker["assigneeAgentId"] == AGENT
    assert desk.bodies(tracker["id"]) == []

    # Once /live-runs recovers and reports idle, the handoff proceeds.
    assert run(desk, [pr], verdict_rows) == {f"PR-6@{HEAD}": states.CHANGES_REQUESTED}
    assert tracker["assigneeAgentId"] == OTHER


def test_land_holds_when_only_approver_is_inactive():
    """CAM-601: a paused approver must not waive paused requests or allow merge."""
    from tests.test_autonomous_merge import CONF, SAFE, Forge, approval
    from tests.test_autonomous_merge import GREEN as MERGE_GREEN
    from tests.test_autonomous_merge import HEAD as MERGE_HEAD
    from tests.test_autonomous_merge import pull as merge_pull

    paused_a = "pc-aaaaaaaa111142228333444444444444"
    paused_b = "pc-bbbbbbbb111142228333444444444444"
    pr = merge_pull(requested_reviewers=[{"login": paused_b}])
    forge = Forge([pr], [approval(paused_a)], MERGE_GREEN, SAFE)
    forge.main_statuses = MERGE_GREEN
    head, result = merge.land(
        forge, CONF, pr, inactive_reviewers=frozenset({paused_a, paused_b})
    )
    assert head == MERGE_HEAD
    assert result == f"held: no independent approval stands on {MERGE_HEAD}"
    assert not forge.deleted
    assert not forge.merged


def test_land_clears_inactive_request_when_active_peer_approves():
    """CAM-601: remove paused requested reviewer only after active approval stands."""
    from tests.test_autonomous_merge import CONF, SAFE, SLUG, Forge, approval
    from tests.test_autonomous_merge import GREEN as MERGE_GREEN
    from tests.test_autonomous_merge import HEAD as MERGE_HEAD
    from tests.test_autonomous_merge import pull as merge_pull

    paused_b = "pc-bbbbbbbb111142228333444444444444"
    pr = merge_pull(requested_reviewers=[{"login": paused_b}])
    forge = Forge([pr], [approval("reviewer-a")], MERGE_GREEN, SAFE)
    forge.main_statuses = MERGE_GREEN
    head, result = merge.land(forge, CONF, pr, inactive_reviewers=frozenset({paused_b}))
    assert result == f"merged at {head}"
    assert forge.deleted == [
        (f"/repos/{SLUG}/pulls/7/requested_reviewers", {"reviewers": [paused_b]})
    ]
    assert forge.merged == [
        (f"/repos/{SLUG}/pulls/7/merge", {"Do": "merge", "head_commit_id": MERGE_HEAD})
    ]


def test_land_reports_failure_if_delete_succeeds_but_merge_fails():
    """CAM-601: merge failure after reviewer cleanup leaves PR unmerged for retry."""
    from tests.test_autonomous_merge import CONF, SAFE, SLUG, Board, Forge, approval
    from tests.test_autonomous_merge import GREEN as MERGE_GREEN
    from tests.test_autonomous_merge import HEAD as MERGE_HEAD
    from tests.test_autonomous_merge import pull as merge_pull

    paused_b = "pc-bbbbbbbb111142228333444444444444"
    pr = merge_pull(requested_reviewers=[{"login": paused_b}])
    forge = Forge([pr], [approval("reviewer-a")], MERGE_GREEN, SAFE)
    forge.main_statuses = MERGE_GREEN
    forge.merge_error = RuntimeError("head commit changed")
    result = merge.run(forge, Board(), CONF, NOW)
    assert result[f"PR-7@{MERGE_HEAD}"] == (
        "held: an official review request is still open"
    )
    assert not forge.merged
    with pytest.raises(RuntimeError, match="head commit changed"):
        merge.land(forge, CONF, pr, inactive_reviewers=frozenset({paused_b}))
    assert forge.deleted == [
        (f"/repos/{SLUG}/pulls/7/requested_reviewers", {"reviewers": [paused_b]})
    ]
    assert not forge.merged


def test_merge_run_holds_when_agents_lookup_fails_then_recovers():
    """CAM-601: never fail open and merge when Paperclip /agents cannot be read."""
    from tests.test_autonomous_merge import CONF, SAFE, Forge, approval
    from tests.test_autonomous_merge import GREEN as MERGE_GREEN
    from tests.test_autonomous_merge import HEAD as MERGE_HEAD
    from tests.test_autonomous_merge import pull as merge_pull

    paused_a = "pc-aaaaaaaa111142228333444444444444"
    pr = merge_pull()
    forge = Forge([pr], [approval(paused_a)], MERGE_GREEN, SAFE)
    forge.main_statuses = MERGE_GREEN

    def broken_agents(path, body=None, method=None):
        if path.endswith("/agents"):
            raise RuntimeError("paperclip down")
        return []

    out = merge.run(forge, broken_agents, CONF, NOW)
    assert out == {
        f"PR-7@{MERGE_HEAD}": "held: cannot verify reviewer status in Paperclip"
    }
    assert not forge.deleted
    assert not forge.merged

    # Once /agents recovers and marks paused_a inactive, the PR stays held.
    def healthy_agents(path, body=None, method=None):
        if path.endswith("/agents"):
            return [
                {"id": paused_a[3:], "status": "paused", "lifecycleState": "paused"}
            ]
        return []

    out = merge.run(forge, healthy_agents, CONF, NOW)
    assert out == {
        f"PR-7@{MERGE_HEAD}": f"held: no independent approval stands on {MERGE_HEAD}"
    }
    assert not forge.merged


@pytest.mark.parametrize("bad_payload", [None, {"error": "timeout"}])
def test_busy_issues_defers_on_null_or_malformed_live_runs(bad_payload):
    """CAM-587: only a valid list from /live-runs can prove an issue is idle."""

    def malformed(path, body=None, method=None):
        if path.split("?")[0].endswith("/live-runs"):
            return bad_payload
        return []

    assert board.busy_issues(malformed, "co") is None
    assert board.is_busy({"id": "i1"}, None)


def test_export_readiness_preserves_inactive_reviewers():
    """CAM-601: export readiness rejects a paused sole approver and ignores paused requests."""
    paused_id = "aaaaaaaa-1111-4222-8333-444444444444"
    paused_login = f"pc-{paused_id.replace('-', '')}"
    desk = Paperclip()
    orig = desk.__call__

    class PausedPaperclip:
        def __call__(self, path, body=None, method=None):
            if path.split("?")[0].endswith("/agents"):
                return [
                    {"id": paused_id, "status": "paused", "lifecycleState": "paused"}
                ]
            return orig(path, body, method)

    # Paused sole approver must NOT advertise export-ready.
    pr = pull(requested_reviewers=[{"login": paused_login}])
    paused_row = review(commit=HEAD, user={"login": paused_login})
    tick(PausedPaperclip(), pr, [paused_row])
    tracker = desk.one("PR-6")
    assert not any(landing.EXPORT in str(c) for c in desk.bodies(tracker["id"]))

    # Active peer + paused requested reviewer DOES advertise export-ready.
    desk2 = Paperclip()

    class PausedPaperclip2:
        def __call__(self, path, body=None, method=None):
            if path.split("?")[0].endswith("/agents"):
                return [
                    {"id": paused_id, "status": "paused", "lifecycleState": "paused"}
                ]
            return desk2(path, body, method)

    tick(PausedPaperclip2(), pr, [approved()])
    assert any("Ready to export" in c for c in desk2.bodies(desk2.one("PR-6")["id"]))


def test_defers_reassignment_while_issue_has_running_turn():
    """CAM-587: never cancel a running turn via routine delivery reassignment."""
    author_login = f"pc-{OTHER.replace('-', '')}"
    desk = Paperclip()
    # First pass opens the review task assigned to AGENT.
    pr = pull(user={"login": author_login})
    assert run(desk, [pr], []) == {f"PR-6@{HEAD}": "open"}
    tracker = desk.one("PR-6")
    tracker["assigneeAgentId"] = AGENT

    # Wrap desk to report a running turn on the tracker issue.
    class BusyPaperclip:
        def __call__(self, path, body=None, method=None):
            if path.split("?")[0].endswith("/live-runs"):
                return [{"status": "running", "issueId": tracker["id"]}]
            return desk(path, body, method)

    busy_desk = BusyPaperclip()
    verdict_rows = [review("REQUEST_CHANGES", id=7, user={"login": "reviewer"})]
    assert run(busy_desk, [pr], verdict_rows) == {f"PR-6@{HEAD}": "deferred"}
    assert tracker["assigneeAgentId"] == AGENT
    assert desk.bodies(tracker["id"]) == []

    # Same guard applies to `provide` when the head task is reassigned while busy.
    head_task = desk.one(f"PR-6@{HEAD}")
    assert board.is_busy(head_task, frozenset({head_task["id"]}))
    head_task["assigneeAgentId"] = LEAD
    action, _ = board.provide(
        busy_desk,
        TARGET,
        heads.Head(pr, HEAD, tracker),
        AGENT,
        busy=frozenset({head_task["id"]}),
    )
    assert action == "deferred"
    assert head_task["assigneeAgentId"] == LEAD

    # Once idle, reassignment proceeds and posts the changes-requested comment.
    assert run(desk, [pr], verdict_rows) == {f"PR-6@{HEAD}": states.CHANGES_REQUESTED}
    assert tracker["assigneeAgentId"] == OTHER
    assert desk.bodies(tracker["id"])
