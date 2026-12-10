"""Review-wake classification, check-status, pagination, and scope tests."""

from control_plane.review_wake import reconcile, states
from tests.test_review_wake import (
    AGENT,
    HEAD,
    LEAD,
    NOW,
    OLD,
    TARGET,
    Forge,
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
        Forge([pull(user=author)], [review()], check), desk, target, NOW
    )
    assert result == {f"PR-6@{HEAD}": "check-failed"}
    assert desk.one("PR-6")["assigneeAgentId"] == AGENT
    assert f"PR-6@{HEAD}:land" not in desk.issues
    assert "campo/check" in desk.bodies(desk.one("PR-6")["id"])[0]


def test_a_running_check_on_an_approved_head_still_wakes_the_lead():
    """The check gates landing, not the verdict: campo-merge still waits for green."""
    desk = Paperclip()
    target = mk(lead=LEAD)
    check = [
        {"context": "campo/check", "status": "pending", "id": 7, "commit_id": HEAD}
    ]
    result = reconcile.reconcile(Forge([pull()], [review()], check), desk, target, NOW)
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


def test_a_clamped_page_does_not_truncate_the_listing():
    """The read ends on an empty page, never on a page the server clamped."""

    class Clamped:
        """A server that caps a page at one row whatever `limit` asks."""

        def __init__(self, rows):
            self.rows = rows

        def __call__(self, path, body=None, method=None):
            page = int(path.split("page=")[1].split("&")[0])
            return self.rows[page - 1 : page]

    rows = [pull(1), pull(2), pull(3)]
    assert reconcile.pages(Clamped(rows), "/api/v1/repos/o/r/pulls") == rows


def test_the_reconciler_needs_no_read_user_scope():
    """Reviews name their author, so review_wake never reads `GET /user`."""
    seen = []

    class Watched(Forge):
        def __call__(self, path, body=None, method=None):
            seen.append(path)
            return super().__call__(path, body, method)

    desk = Paperclip()
    assert reconcile.reconcile(Watched([pull()], []), desk, TARGET, NOW) == {
        f"PR-6@{HEAD}": "open"
    }
    assert not [path for path in seen if path.rstrip("/").endswith("/user")]
