"""A pull request head is always driven to its next action, and only once.

The reconciler is stateless, so every test here runs it against a fake Forgejo
and a fake Paperclip that remember only what a real Paperclip would remember:
issues by idempotency key and comments by issue.
"""

import threading
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.error import URLError

import pytest

from control_plane.review_wake import board, pool, reconcile, states

HEAD, OLD = "b" * 40, "a" * 40
AGENT = "11111111-2222-4333-8444-555555555555"
OTHER = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
LEAD = "99999999-8888-4777-8666-555555555555"
ROSTER = pool.Roster("qa", members=(AGENT,), ranked=(AGENT,))


def mk(roster=ROSTER, **extra):
    return reconcile.Target(
        "campo-team/campo", "co", "proj", "qa", roster=roster, **extra
    )


TARGET = mk()
ROUTE = "/api/v1/repos/campo-team/campo"
NOW = datetime(2026, 12, 9, 12, 0, tzinfo=UTC)


def review(state="APPROVED", commit=HEAD, **extra):
    return {
        "state": state,
        "commit_id": commit,
        "stale": False,
        "dismissed": False,
        **extra,
    }


class Forge:
    def __init__(self, pulls, reviews, statuses=None):
        self.pulls, self.reviews = pulls, reviews
        self.statuses = statuses or []

    def __call__(self, path, body=None, method=None):
        if "/reviews" in path:
            return self.reviews if "page=1&" in path else []
        if "/statuses" in path:
            return self.statuses if "page=1&" in path else []
        return self.pulls if "page=1&" in path else []


class Paperclip:
    """Remembers issues by idempotency key and comments by issue."""

    def __init__(self):
        self.issues, self.comments, self.sent = {}, {}, []

    def __call__(self, path, body=None, method=None):
        route = path.split("?")[0]
        self.sent.append((method or ("POST" if body else "GET"), path, body))
        if method == "PATCH":
            self.find(path).update(body)
            return self.find(path)
        if body is None:
            if route.endswith("/comments"):
                issue_id = route.split("/")[3]
                return [{"body": text} for text in self.comments.get(issue_id, [])]
            return list(self.issues.values())
        if route.endswith("/comments"):
            issue_id = route.split("/")[3]
            self.comments.setdefault(issue_id, []).append(body["body"])
            return {"id": f"c{len(self.comments[issue_id])}"}
        self.issues.setdefault(
            body["idempotencyKey"],
            {"id": f"i{len(self.issues)}", "projectId": body["projectId"], **body},
        )
        return self.issues[body["idempotencyKey"]]

    def find(self, path):
        return next(
            issue for issue in self.issues.values() if path.endswith("/" + issue["id"])
        )

    def one(self, key):
        return self.issues[key]

    def bodies(self, issue_id):
        return self.comments.get(issue_id, [])


def pull(number=6, head=HEAD, **extra):
    stamps = {
        "updated_at": NOW.isoformat(),
        "created_at": (NOW - timedelta(hours=2)).isoformat(),
    }
    return {"number": number, "title": "t", "head": {"sha": head}, **stamps, **extra}


def run(desk, pulls, reviews, target=TARGET, now=NOW):
    return reconcile.reconcile(Forge(pulls, reviews), desk, target, now)


def test_new_head_creates_one_assigned_task_and_rerun_adds_none():
    desk = Paperclip()
    first = run(desk, [pull()], [])
    again = run(desk, [pull()], [])
    assert first == again == {f"PR-6@{HEAD}": "open"}
    assert set(desk.issues) == {"PR-6", f"PR-6@{HEAD}"}
    task = desk.one(f"PR-6@{HEAD}")
    assert task["assigneeAgentId"] == AGENT
    assert HEAD in task["description"]
    assert task["reviewPolicy"] == "not_creator"
    assert task["parentId"] == desk.one("PR-6")["id"]
    # Review policy alone leaves the review stage unset, and Paperclip answers
    # 422 on the move to in_review: the stage names the reviewer whose verdict counts.
    assert task["executionPolicy"] == {
        "stages": [
            {"type": "review", "participants": [{"type": "agent", "agentId": AGENT}]}
        ]
    }


@pytest.mark.parametrize(
    "rows",
    [
        [review("PENDING")],
        [review(commit=OLD)],
        [review(stale=True)],
        [review(dismissed=True)],
        [],
    ],
)
def test_review_that_does_not_count_still_wakes_the_reviewer(rows):
    desk = Paperclip()
    assert run(desk, [pull()], rows)[f"PR-6@{HEAD}"] == "open"
    assert desk.one(f"PR-6@{HEAD}")["assigneeAgentId"] == AGENT


def test_approved_head_wakes_the_lead_to_land_it():
    desk = Paperclip()
    target = mk(lead=LEAD)
    result = run(desk, [pull()], [review()], target)
    assert result == {f"PR-6@{HEAD}": "approved"}
    land = desk.one(f"PR-6@{HEAD}:land")
    assert land["assigneeAgentId"] == LEAD
    assert land["parentId"] == desk.one("PR-6")["id"]
    assert "executionPolicy" not in land
    assert f"PR-6@{HEAD}" not in desk.issues


def test_changes_requested_wakes_the_author_and_names_the_review():
    desk = Paperclip()
    author = {"login": "pc-" + AGENT.replace("-", "")}
    rows = [review("REQUEST_CHANGES", user={"login": "reviewer"}, id=42)]
    result = run(desk, [pull(user=author)], rows)
    assert result == {f"PR-6@{HEAD}": "changes-requested"}
    tracker = desk.one("PR-6")
    assert tracker["assigneeAgentId"] == AGENT
    assert any("42" in text for text in desk.bodies(tracker["id"]))


def test_approval_of_an_older_commit_is_stale_and_needs_a_fresh_review():
    desk = Paperclip()
    target = mk(lead=LEAD)
    assert run(desk, [pull(head=OLD)], [review(commit=OLD)], target) == {
        f"PR-6@{OLD}": "approved"
    }
    result = run(desk, [pull(head=HEAD)], [review(commit=OLD, stale=True)], target)
    assert result == {f"PR-6@{HEAD}": "open"}
    assert desk.one(f"PR-6@{HEAD}")["assigneeAgentId"] == AGENT


def test_superseded_head_task_is_closed_once():
    desk = Paperclip()
    run(desk, [pull(head=OLD)], [])
    result = run(desk, [pull(head=HEAD)], [])
    assert result == {f"PR-6@{HEAD}": "open"}
    assert desk.one(f"PR-6@{OLD}")["status"] == "done"
    before = len(desk.sent)
    run(desk, [pull(head=HEAD)], [])
    assert [method for method, _, _ in desk.sent[before:]].count("PATCH") == 0


def test_superseded_land_task_is_closed_when_the_head_moves():
    desk = Paperclip()
    target = mk(lead=LEAD)
    run(desk, [pull(head=HEAD)], [review()], target)
    run(desk, [pull(head=OLD)], [review(commit=OLD, stale=True)], target)
    assert desk.one(f"PR-6@{HEAD}:land")["status"] == "done"


def test_a_stalled_head_is_nudged_once_then_escalated_once():
    desk = Paperclip()
    target = mk(lead=LEAD, sla_hours=1)
    quiet = pull(updated_at=(NOW - timedelta(minutes=90)).isoformat())
    assert run(desk, [quiet], [], target) == {f"PR-6@{HEAD}": "nudge"}
    task = desk.one(f"PR-6@{HEAD}")["id"]
    assert run(desk, [quiet], [], target) == {f"PR-6@{HEAD}": "nudge"}
    assert run(desk, [quiet], [], target) == {f"PR-6@{HEAD}": "nudge"}
    assert len([text for text in desk.bodies(task) if "waited an SLA" in text]) == 1
    long = pull(updated_at=(NOW - timedelta(hours=3)).isoformat())
    assert run(desk, [long], [], target) == {f"PR-6@{HEAD}": "escalated"}
    assert desk.one("PR-6")["assigneeAgentId"] == LEAD


def test_a_reviewer_who_is_the_author_fails_loudly_instead_of_stalling():
    desk = Paperclip()
    solo = mk(lead=AGENT)
    author = {"login": "pc-" + AGENT.replace("-", "")}
    result = run(desk, [pull(user=author)], [], solo)
    assert result[f"PR-6@{HEAD}"].startswith(reconcile.FAILED)
    assert "no eligible reviewer" in result[f"PR-6@{HEAD}"]


def test_author_self_comment_must_not_count_as_review():
    rows = [review("COMMENT", user={"login": "author"})]
    result = run(Paperclip(), [pull(user={"login": "author"})], rows)
    assert result == {f"PR-6@{HEAD}": "open"}


def test_comment_from_anyone_is_no_verdict():
    rows = [review("COMMENT", user={"login": "bystander"})]
    assert run(Paperclip(), [pull()], rows)[f"PR-6@{HEAD}"] == "open"


def test_verdict_from_someone_else_counts_but_the_authors_does_not():
    author = {"login": "author"}
    rows = [review("REQUEST_CHANGES", user=author)]
    assert run(Paperclip(), [pull(user=author)], rows)
    rows = [review("APPROVED", user={"login": "reviewer"})]
    assert run(Paperclip(), [pull(user=author)], rows) == {f"PR-6@{HEAD}": "approved"}


def test_one_failing_pull_request_does_not_stop_the_others():
    class Flaky(Forge):
        def __call__(self, path, body=None, method=None):
            if "/pulls/6/reviews" in path:
                raise RuntimeError("GET returned HTTP 502")
            return super().__call__(path, body, method)

    desk = Paperclip()
    result = reconcile.reconcile(Flaky([pull(6), pull(7, OLD)], []), desk, TARGET, NOW)
    assert result[f"PR-6@{HEAD}"].startswith(reconcile.FAILED)
    assert result[f"PR-7@{OLD}"] == "open"


@pytest.mark.parametrize(
    "error", [URLError("connection refused"), ValueError("bad json")]
)
def test_network_and_json_errors_on_one_pr_do_not_stop_others(error):
    class Flaky(Forge):
        def __call__(self, path, body=None, method=None):
            if "/pulls/6/reviews" in path:
                raise error
            return super().__call__(path, body, method)

    desk = Paperclip()
    result = reconcile.reconcile(Flaky([pull(6), pull(7, OLD)], []), desk, TARGET, NOW)
    assert result[f"PR-6@{HEAD}"].startswith(reconcile.FAILED)
    assert result[f"PR-7@{OLD}"] == "open"


def test_a_reviewed_head_posts_nothing_new_and_only_opens_the_land_task_once():
    desk = Paperclip()
    target = mk(lead=LEAD)
    run(desk, [pull()], [review()], target)
    written = len(desk.sent)
    run(desk, [pull()], [review()], target)
    second = [(method, path) for method, path, _ in desk.sent[written:]]
    assert [row for row in second if row[0] == "PATCH"] == []
    assert not any(
        path.endswith("/comments") and body for _, path, body in desk.sent[written:]
    )
    assert set(desk.issues) == {"PR-6", f"PR-6@{HEAD}:land"}
    assert not desk.bodies(desk.one("PR-6")["id"])


def test_reopen_patches_before_commenting():
    desk = Paperclip()
    run(desk, [pull()], [])
    task_id = desk.one(f"PR-6@{HEAD}")["id"]
    desk.one(f"PR-6@{HEAD}")["status"] = "done"
    desk.sent.clear()
    assert run(desk, [pull()], []) == {f"PR-6@{HEAD}": "reopened"}
    writes = [
        method
        for method, path, _ in desk.sent
        if path.startswith(f"/api/issues/{task_id}") and method != "GET"
    ]
    assert writes == ["PATCH", "POST"]
    assert len(desk.bodies(task_id)) == 1


def test_requested_agent_account_is_the_reviewer():
    account = "pc-" + OTHER.replace("-", "")
    requested = pull(requested_reviewers=[{"login": account}, {"login": "human"}])
    assert reconcile.reviewer(requested, TARGET) == OTHER
    human = pull(requested_reviewers=[{"login": "human"}])
    assert reconcile.reviewer(human, TARGET) == AGENT


def test_the_author_is_never_picked_as_the_reviewer():
    author = {"login": "pc-" + AGENT.replace("-", "")}
    both = mk(pool.Roster("qa", members=(AGENT, OTHER), ranked=(AGENT, OTHER)))
    assert reconcile.reviewer(pull(user=author), both) == OTHER
    assert reconcile.reviewer(pull(user={"login": "human"}), both) == AGENT


COOLED = {OTHER: "tarik: quota group claude cooling until 2026-12-09T13:00Z"}


def test_a_cooled_requested_reviewer_is_skipped_for_the_next_pool_member():
    account = "pc-" + OTHER.replace("-", "")
    roster = pool.Roster("qa", (AGENT, OTHER), (AGENT,), COOLED)
    asked = pull(requested_reviewers=[{"login": account}])
    assert reconcile.reviewer(asked, mk(roster)) == AGENT


def test_the_head_waits_once_when_every_reviewer_is_cooling():
    desk = Paperclip()
    roster = pool.Roster("qa", (OTHER,), (), COOLED)
    target = mk(roster)
    first = run(desk, [pull()], [], target)
    again = run(desk, [pull()], [], target)
    assert first == again == {f"PR-6@{HEAD}": "waiting"}
    assert f"PR-6@{HEAD}" not in desk.issues  # nobody is woken
    tracker = desk.one("PR-6")
    waits = [t for t in desk.bodies(tracker["id"]) if "No reviewer is available" in t]
    assert len(waits) == 1
    assert "tarik" in waits[0]
    # the reset passes: the next pass opens the task for the free member
    free = mk(pool.Roster("qa", (OTHER,), (OTHER,)))
    assert run(desk, [pull()], [], free) == {f"PR-6@{HEAD}": "open"}
    assert desk.one(f"PR-6@{HEAD}")["assigneeAgentId"] == OTHER


def test_a_cooled_author_is_not_woken_for_changes():
    desk = Paperclip()
    author = {"login": "pc-" + OTHER.replace("-", "")}
    rows = [review("REQUEST_CHANGES", user={"login": "reviewer"}, id=42)]
    roster = pool.Roster("qa", (AGENT,), (AGENT,), COOLED)
    result = run(desk, [pull(user=author)], rows, mk(roster))
    assert result == {f"PR-6@{HEAD}": "waiting"}
    assert "assigneeAgentId" not in desk.one("PR-6")
    assert not [call for call in desk.sent if call[0] == "PATCH"]
    ready = mk(pool.Roster("qa", (AGENT,), (AGENT,)))
    assert run(desk, [pull(user=author)], rows, ready) == {
        f"PR-6@{HEAD}": "changes-requested"
    }
    assert desk.one("PR-6")["assigneeAgentId"] == OTHER


def test_the_tracker_is_assigned_to_the_lead_or_nobody():
    desk = Paperclip()
    run(desk, [pull()], [])
    assert "assigneeAgentId" not in desk.one("PR-6")
    desk = Paperclip()
    run(desk, [pull()], [], mk(lead=LEAD))
    assert desk.one("PR-6")["assigneeAgentId"] == LEAD


def test_each_open_pull_request_gets_its_own_task():
    desk = Paperclip()
    result = run(desk, [pull(6), pull(7, OLD)], [])
    assert set(result) == {f"PR-6@{HEAD}", f"PR-7@{OLD}"}


def test_task_outside_project_is_refused():
    def elsewhere(path, body=None, method=None):
        return {"id": "x", "status": "todo", "projectId": "other"}

    with pytest.raises(RuntimeError, match="outside"):
        reconcile.wake(elsewhere, TARGET, pull(), HEAD)


def test_http_refuses_redirects_without_following():
    seen = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append((self.path, self.headers.get("Authorization")))
            self.send_response(302)
            self.send_header("Location", f"http://127.0.0.1:{server.server_port}/leak")
            self.end_headers()

        def log_message(self, format, *args):  # noqa: A002 -- stdlib signature
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        call = reconcile.http(
            f"http://127.0.0.1:{server.server_port}", "token secret-value"
        )
        with pytest.raises(RuntimeError, match="HTTP 302"):
            call("/start")
    finally:
        server.shutdown()
        server.server_close()
    assert seen == [("/start", "token secret-value")]


def test_facts_travel_with_the_task_so_the_reviewer_needs_no_lookup():
    desk = Paperclip()
    run(desk, [pull(user={"login": "someone else"})], [])
    task = desk.one(f"PR-6@{HEAD}")
    assert task["idempotencyKey"] == board.key(6, HEAD)
    assert "campo-team/campo" in task["description"]
    assert HEAD in task["description"]
    assert task["parentId"] == desk.one("PR-6")["id"]
    assert states.state([], HEAD) == states.NEEDS_REVIEW


def stamped(desk):
    """Every write that put an execution policy on an issue."""
    return [
        row
        for row in desk.sent
        if row[0] == "PATCH" and row[2] and "executionPolicy" in row[2]
    ]


def test_backfill_stamps_the_default_review_stage_exactly_once():
    """Paperclip has no project-level default, so an open issue gets one here."""
    desk = Paperclip()
    desk.issues["issue"] = {
        "id": "i9",
        "projectId": "proj",
        "title": "an engineering issue",
        "status": "todo",
        "assigneeAgentId": OTHER,
    }
    target = mk(lead=LEAD)
    run(desk, [pull()], [], target)
    assert desk.one("issue")["executionPolicy"] == {
        "stages": [
            {"type": "review", "participants": [{"type": "agent", "agentId": AGENT}]}
        ]
    }
    assert len(stamped(desk)) == 1
    run(desk, [pull()], [], target)
    assert len(stamped(desk)) == 1


def test_backfill_falls_back_to_the_lead_for_an_issue_assigned_to_the_reviewer():
    desk = Paperclip()
    desk.issues["issue"] = {
        "id": "i9",
        "projectId": "proj",
        "title": "the reviewer's own issue",
        "status": "todo",
        "assigneeAgentId": AGENT,
    }
    target = mk(lead=LEAD)
    run(desk, [pull()], [], target)
    assert desk.one("issue")["executionPolicy"]["stages"][0]["participants"] == [
        {"type": "agent", "agentId": LEAD}
    ]


def test_backfill_leaves_the_reconcilers_own_issues_alone():
    """A head task carries its own stage; a tracker is not a review request."""
    desk = Paperclip()
    run(desk, [pull()], [])
    assert "executionPolicy" not in desk.one("PR-6")
    assert stamped(desk) == []


def test_wake_comments_carry_the_contract_marker_and_repeat_nothing():
    """The marker names the transition, so a second run over the same facts is silent."""
    desk = Paperclip()
    target = mk(lead=LEAD, sla_hours=1)
    quiet = pull(updated_at=(NOW - timedelta(minutes=90)).isoformat())
    assert run(desk, [quiet], [], target) == {f"PR-6@{HEAD}": "nudge"}
    task = desk.one(f"PR-6@{HEAD}")["id"]
    assert f"<!-- campo:review-wake:PR-6@{HEAD}:nudge -->" in desk.bodies(task)[0]
    written = len(desk.sent)
    assert run(desk, [quiet], [], target) == {f"PR-6@{HEAD}": "nudge"}
    # The tracker and the head task are re-sent every run, and Paperclip dedupes
    # them on their idempotency key; a comment is the only write that would show.
    assert [
        row
        for row in desk.sent[written:]
        if row[0] == "POST" and row[1].endswith("/comments")
    ] == []
    long = pull(updated_at=(NOW - timedelta(hours=3)).isoformat())
    assert run(desk, [long], [], target) == {f"PR-6@{HEAD}": "escalated"}
    assert f"<!-- campo:review-wake:PR-6@{HEAD}:stall -->" in desk.bodies(task)[-1]


def test_paperclip_from_env_prefers_owner_session_and_falls_back_to_bearer(
    monkeypatch,
):
    seen: list[tuple[str, str, str, str | None]] = []

    def fake_owner(origin, email, password):
        seen.append(("owner", origin, email, password))
        return lambda path, body=None, method=None: {"mode": "owner"}

    def fake_http(origin, header, extra=None):
        seen.append(("http", origin, header, (extra or {}).get("X-Paperclip-Run-Id")))
        return lambda path, body=None, method=None: {"mode": "bearer"}

    monkeypatch.setattr(reconcile, "paperclip_owner", fake_owner)
    monkeypatch.setattr(reconcile, "http", fake_http)
    monkeypatch.setenv("PAPERCLIP_API_URL", "http://127.0.0.1:3100")
    monkeypatch.setenv("PAPERCLIP_API_KEY", "pc-key")
    monkeypatch.setenv("PAPERCLIP_RUN_ID", "run-123")
    monkeypatch.setenv("PAPERCLIP_OWNER_EMAIL", "owner@example.test")
    monkeypatch.setenv("PAPERCLIP_OWNER_PASSWORD", "owner-pw")

    assert reconcile.paperclip_from_env()("/api/health") == {"mode": "owner"}
    assert seen[-1] == (
        "owner",
        "http://127.0.0.1:3100",
        "owner@example.test",
        "owner-pw",
    )

    monkeypatch.delenv("PAPERCLIP_OWNER_EMAIL")
    monkeypatch.delenv("PAPERCLIP_OWNER_PASSWORD")
    assert reconcile.paperclip_from_env()("/api/health") == {"mode": "bearer"}
    assert seen[-1] == ("http", "http://127.0.0.1:3100", "Bearer pc-key", "run-123")
