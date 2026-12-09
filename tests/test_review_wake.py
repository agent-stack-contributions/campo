"""A new pull request head wakes its reviewer once, and a reviewed head stays quiet."""

import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.error import URLError

import pytest

from campo_app.review_wake import reconcile

HEAD, OLD = "b" * 40, "a" * 40
AGENT = "11111111-2222-4333-8444-555555555555"
OTHER = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
TARGET = reconcile.Target("campo-team", "campo", "co", "proj", AGENT)
ROUTE = "/api/v1/repos/campo-team/campo"


def review(state="APPROVED", commit=HEAD, **extra):
    return {
        "state": state,
        "commit_id": commit,
        "stale": False,
        "dismissed": False,
        **extra,
    }


class Forge:
    def __init__(self, pulls, reviews):
        self.pulls, self.reviews = pulls, reviews

    def __call__(self, path, body=None, method=None):
        if "/reviews" in path:
            return self.reviews if "page=1&" in path else []
        return self.pulls if "page=1&" in path else []


class Paperclip:
    """Remembers issues by idempotency key, as Paperclip does."""

    def __init__(self):
        self.issues, self.sent = {}, []

    def __call__(self, path, body=None, method=None):
        self.sent.append((method or "POST", path, body))
        if path.endswith("/issues"):
            key = body["idempotencyKey"]
            self.issues.setdefault(
                key,
                {"id": f"i{len(self.issues)}", "projectId": body["projectId"], **body},
            )
            return self.issues[key]
        if method == "PATCH":
            self.issues[
                next(k for k, v in self.issues.items() if path.endswith(v["id"]))
            ].update(body)
        return None


def pull(number=6, head=HEAD, **extra):
    return {"number": number, "title": "t", "head": {"sha": head}, **extra}


def test_new_head_creates_one_assigned_task_and_rerun_adds_none():
    desk = Paperclip()
    forge = Forge([pull()], [])
    first = reconcile.reconcile(forge, desk, TARGET)
    again = reconcile.reconcile(forge, desk, TARGET)
    assert first == again == {f"PR-6@{HEAD}": "open"}
    assert list(desk.issues) == [f"PR-6@{HEAD}"]
    (issue,) = desk.issues.values()
    assert issue["assigneeAgentId"] == AGENT
    assert HEAD in issue["description"]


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
    assert reconcile.reconcile(Forge([pull()], rows), desk, TARGET)
    assert desk.issues


@pytest.mark.parametrize("state", ["APPROVED", "REQUEST_CHANGES"])
def test_review_of_this_head_needs_no_task(state):
    desk = Paperclip()
    assert reconcile.reconcile(Forge([pull()], [review(state)]), desk, TARGET) == {}
    assert not desk.sent


AUTHOR = {"login": "author"}


def test_author_self_comment_must_not_count_as_review():
    rows = [review("COMMENT", user=AUTHOR)]
    result = reconcile.reconcile(Forge([pull(user=AUTHOR)], rows), Paperclip(), TARGET)
    assert result == {f"PR-6@{HEAD}": "open"}


def test_comment_from_anyone_is_no_verdict():
    rows = [review("COMMENT", user={"login": "bystander"})]
    assert reconcile.reconcile(Forge([pull(user=AUTHOR)], rows), Paperclip(), TARGET)


def test_verdict_from_someone_else_counts_but_the_authors_does_not():
    rows = [review("REQUEST_CHANGES", user=AUTHOR)]
    assert reconcile.reconcile(Forge([pull(user=AUTHOR)], rows), Paperclip(), TARGET)
    rows = [review("APPROVED", user={"login": "reviewer"})]
    forge = Forge([pull(user=AUTHOR)], rows)
    assert reconcile.reconcile(forge, Paperclip(), TARGET) == {}


def test_one_failing_pull_request_does_not_stop_the_others():
    class Flaky(Forge):
        def __call__(self, path, body=None, method=None):
            if "/pulls/6/reviews" in path:
                raise RuntimeError("GET returned HTTP 502")
            return super().__call__(path, body, method)

    desk = Paperclip()
    result = reconcile.reconcile(Flaky([pull(6), pull(7, OLD)], []), desk, TARGET)
    assert result[f"PR-6@{HEAD}"].startswith(reconcile.FAILED)
    assert result[f"PR-7@{OLD}"] == "open"


def test_reopen_patches_before_commenting():
    desk = Paperclip()
    forge = Forge([pull()], [])
    reconcile.reconcile(forge, desk, TARGET)
    next(iter(desk.issues.values()))["status"] = "done"
    desk.sent.clear()
    reconcile.reconcile(forge, desk, TARGET)
    assert [m for m, _, _ in desk.sent] == ["POST", "PATCH", "POST"]


def test_push_after_approval_wakes_for_the_new_commit_only():
    desk = Paperclip()
    approved = [review(commit=OLD)]
    assert reconcile.reconcile(Forge([pull(head=OLD)], approved), desk, TARGET) == {}
    stale = [review(commit=OLD, stale=True)]
    result = reconcile.reconcile(Forge([pull(head=HEAD)], stale), desk, TARGET)
    assert result == {f"PR-6@{HEAD}": "open"}
    assert list(desk.issues) == [f"PR-6@{HEAD}"]


def test_closed_task_for_unreviewed_head_is_reopened_with_reviewer_set():
    desk = Paperclip()
    forge = Forge([pull()], [])
    reconcile.reconcile(forge, desk, TARGET)
    (issue,) = desk.issues.values()
    issue["status"] = "done"
    assert reconcile.reconcile(forge, desk, TARGET) == {f"PR-6@{HEAD}": "reopened"}
    assert issue["status"] == "todo"
    assert issue["assigneeAgentId"] == AGENT


def test_requested_agent_account_is_the_reviewer():
    account = "pc-" + OTHER.replace("-", "")
    requested = pull(requested_reviewers=[{"login": account}, {"login": "human"}])
    assert reconcile.reviewer(requested, AGENT) == OTHER
    assert (
        reconcile.reviewer(pull(requested_reviewers=[{"login": "human"}]), AGENT)
        == AGENT
    )


def test_each_open_pull_request_gets_its_own_task():
    desk = Paperclip()
    result = reconcile.reconcile(Forge([pull(6), pull(7, OLD)], []), desk, TARGET)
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
    result = reconcile.reconcile(Flaky([pull(6), pull(7, OLD)], []), desk, TARGET)
    assert result[f"PR-6@{HEAD}"].startswith(reconcile.FAILED)
    assert result[f"PR-7@{OLD}"] == "open"
