"""Delivery classification, check-status, and scope tests."""

from control_plane.delivery import reconcile, states
from tests.test_delivery import (
    AGENT,
    HEAD,
    LEAD,
    NOW,
    OLD,
    TARGET,
    FakeGitProvider,
    Paperclip,
    mk,
    pull,
    review,
    run,
)


def test_classify_is_what_routes_a_head_and_a_draft_is_never_offered():
    """`route_pull` runs `states.classify()`, and a draft is not offered for review."""
    desk = Paperclip()
    assert run(desk, [pull(draft=True)], []) == {f"PR-6@{HEAD}": states.DRAFT}
    assert desk.issues == {}
    assert [row for row in desk.sent if row[0] != "GET"] == []


def test_classify_reads_the_draft_flag_and_the_check_state():
    policy = states.Policy(AGENT, lead=LEAD)
    assert states.classify(pull(draft=True), [], [], policy, NOW).state == states.DRAFT
    bad = [{"context": "campo/check", "status": "error", "id": 9, "commit_id": HEAD}]
    verdict = states.classify(pull(), [review()], bad, policy, NOW)
    assert verdict.state == states.CHECK_FAILED
    assert verdict.reason


def test_a_failed_campo_check_on_an_approved_head_wakes_the_author():
    desk = Paperclip()
    target = mk(lead=LEAD)
    author = {"login": "pc-" + AGENT.replace("-", "")}
    check = [
        {"context": "campo/check", "status": "failure", "id": 7, "commit_id": HEAD}
    ]
    result = reconcile.reconcile(
        FakeGitProvider([pull(user=author)], [review()], check), desk, target, NOW
    )
    assert result == {f"PR-6@{HEAD}": "check-failed"}
    assert desk.one("PR-6")["assigneeAgentId"] == AGENT
    assert f"campo-team/campo:PR-6@{HEAD}:land" not in desk.issues
    assert "campo/check" in desk.bodies(desk.one("PR-6")["id"])[0]


def test_a_running_check_on_an_approved_head_still_wakes_the_lead():
    """The check gates landing, not the verdict: campo-merge still waits for green."""
    desk = Paperclip()
    target = mk(lead=LEAD)
    check = [
        {"context": "campo/check", "status": "pending", "id": 7, "commit_id": HEAD}
    ]
    result = reconcile.reconcile(
        FakeGitProvider([pull()], [review()], check), desk, target, NOW
    )
    assert result == {f"PR-6@{HEAD}": "approved"}


def test_stale_approval_ignores_the_authors_own_and_dismissed_reviews():
    """Only an independent, undismissed approval is a stale approval."""
    mine = review(commit=OLD, user={"login": "author"}, id=1)
    dismissed = review(commit=OLD, dismissed=True, id=2)
    theirs = review(commit=OLD, id=3)
    assert states.state([mine], HEAD, "author") == states.NEEDS_REVIEW
    assert states.state([dismissed], HEAD, "author") == states.NEEDS_REVIEW
    assert states.state([mine, dismissed], HEAD, "author") == states.NEEDS_REVIEW
    assert states.state([theirs], HEAD, "author") == states.STALE_APPROVAL


def test_the_reconciler_needs_no_read_user_scope():
    """Reviews name their author, so `GitProvider` never reads `/user`."""
    from control_plane.git_provider import GitProvider

    provider = FakeGitProvider([pull()], [])
    assert isinstance(provider, GitProvider)
    assert not hasattr(provider, "get_user")
    desk = Paperclip()
    assert reconcile.reconcile(provider, desk, TARGET, NOW) == {f"PR-6@{HEAD}": "open"}
