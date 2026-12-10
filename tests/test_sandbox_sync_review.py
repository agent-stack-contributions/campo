"""A repository sync merges itself once a teammate approves it."""

import json

import pytest

from control_plane.sandbox import cli, forge, handoff, services, sync_review, team

HEAD, MAIN = "b" * 40, "a" * 40


class FakeApi(services.Api):
    """Answers each call from a route table and records what was sent."""

    def __init__(self, routes):
        super().__init__("http://127.0.0.1:3000")
        self.authenticate("owner", "fixture")
        self.routes, self.sent = routes, []

    def call(self, path, body=None, *, method=None, form=False):
        self.sent.append(
            (method or ("POST" if body is not None else "GET"), path, body)
        )
        answer = self.routes.get(path)
        return answer(body) if callable(answer) else answer

    def object(self, path):
        return self.call(path)


class PagedRepository(forge.Repository):
    """Reads lists from the route table; paging is tested with the clients."""

    def pages(self, path):
        return self.api.call(self.route + path)


def review(user, state, commit=HEAD, **extra):
    return {
        "user": {"login": user},
        "state": state,
        "commit_id": commit,
        "official": True,
        "stale": False,
        "dismissed": False,
        **extra,
    }


PULL = {"number": 7, "head": {"sha": HEAD}}
ROUTE = "/api/v1/repos/campo-team/app"


def repository(reviews, tmp_path=None):
    api = FakeApi({f"{ROUTE}/pulls/7/reviews": reviews, f"{ROUTE}/pulls/7/merge": None})
    return PagedRepository(api, "app", "fixture", "campo-team", tmp_path)


@pytest.mark.parametrize(
    ("reviews", "verdict"),
    [
        ([], "pending"),
        ([review("quality", "APPROVED")], "approved"),
        ([review("quality", "APPROVED", MAIN)], "pending"),
        ([review("quality", "APPROVED", stale=True)], "pending"),
        ([review("quality", "APPROVED", official=False)], "pending"),
        ([review("quality", "APPROVED", dismissed=True)], "pending"),
        ([review("quality", "COMMENT")], "pending"),
        (
            [review("quality", "APPROVED"), review("architecture", "REQUEST_CHANGES")],
            "changes_requested",
        ),
        (
            [review("quality", "REQUEST_CHANGES"), review("quality", "APPROVED")],
            "approved",
        ),
        (
            [
                review(
                    "quality", "APPROVED", id=2, submitted_at="2026-12-08T10:05:00Z"
                ),
                review(
                    "quality",
                    "REQUEST_CHANGES",
                    id=1,
                    submitted_at="2026-12-08T10:00:00Z",
                ),
            ],
            "approved",
        ),
        (
            [
                review(
                    "quality",
                    "REQUEST_CHANGES",
                    id=2,
                    submitted_at="2026-12-08T10:05:00Z",
                ),
                review(
                    "quality", "APPROVED", id=1, submitted_at="2026-12-08T10:00:00Z"
                ),
            ],
            "changes_requested",
        ),
    ],
)
def test_approval_counts_each_reviewers_latest_verdict_on_the_head(reviews, verdict):
    assert forge.approval(repository(reviews), PULL, HEAD) == verdict


def test_an_approved_sync_fast_forwards_and_closes_its_task(tmp_path, monkeypatch):
    repo = repository([review("quality", "APPROVED")], tmp_path)
    tasks = []

    def request(*args):
        tasks.append(args)
        return {"id": "t"}

    monkeypatch.setattr(sync_review, "request", request)
    monkeypatch.setattr(
        sync_review, "complete", lambda *args: tasks.append(("complete", *args))
    )
    monkeypatch.setattr(forge, "current_main", lambda *args: HEAD)
    result = forge.advance(repo, tmp_path, MAIN, HEAD, PULL)
    assert result == {"merged": True, "head": HEAD, "number": 7}
    assert (
        "POST",
        f"{ROUTE}/pulls/7/merge",
        {"Do": "fast-forward-only", "head_commit_id": HEAD},
    ) in repo.api.sent
    assert tasks == [
        (tmp_path, "app", PULL, MAIN, HEAD),
        ("complete", tmp_path, {"id": "t"}, PULL, HEAD),
    ]


def test_a_pending_sync_names_its_task_and_does_not_merge(tmp_path, monkeypatch):
    repo = repository([], tmp_path)
    monkeypatch.setattr(
        sync_review, "request", lambda *args: {"id": "t", "identifier": "CAM-16"}
    )
    result = forge.advance(repo, tmp_path, MAIN, HEAD, PULL)
    assert result == {
        "merged": False,
        "head": HEAD,
        "number": 7,
        "owner": "campo-team",
        "review": "pending",
        "task": "CAM-16",
    }
    assert not any(path.endswith("/merge") for _, path, _ in repo.api.sent)


def test_a_merge_that_leaves_main_behind_fails(tmp_path, monkeypatch):
    repo = repository([review("quality", "APPROVED")])
    monkeypatch.setattr(forge, "current_main", lambda *args: MAIN)
    with pytest.raises(RuntimeError, match="did not fast-forward"):
        forge.advance(repo, tmp_path, MAIN, HEAD, PULL)


def test_the_lead_gets_one_review_task_per_revision(tmp_path, monkeypatch):
    (tmp_path / team.POLICY).write_text(
        json.dumps({"companyId": "c", "projectId": "p"})
    )
    api = FakeApi(
        {
            "/api/projects/p": {"leadAgentId": "lead"},
            "/api/companies/c/issues": lambda body: {
                "id": "t",
                "identifier": "CAM-16",
                "projectId": body["projectId"],
                "status": "todo",
            },
            "/api/issues/t/comments": None,
            "/api/issues/t": None,
        }
    )
    monkeypatch.setattr(team, "paperclip_owner", lambda directory, managed: api)
    issue = sync_review.request(tmp_path, "app", PULL, MAIN, HEAD)
    assert issue is not None
    _, path, body = api.sent[-1]
    assert path == "/api/companies/c/issues"
    assert body["assigneeAgentId"] == "lead"
    assert body["projectId"] == "p"
    assert body["idempotencyKey"] == f"campo-repo-sync:app:{HEAD}"
    assert "#7" in body["description"]
    assert "Don't merge it" in body["description"]
    sync_review.complete(tmp_path, issue, PULL, HEAD)
    assert api.sent[-1] == ("PATCH", "/api/issues/t", {"status": "done"})
    count = len(api.sent)
    sync_review.complete(tmp_path, issue | {"status": "done"}, PULL, HEAD)
    assert len(api.sent) == count


def test_a_rerun_for_the_same_revision_reuses_its_task(tmp_path, monkeypatch):
    (tmp_path / team.POLICY).write_text(
        json.dumps({"companyId": "c", "projectId": "p"})
    )
    created: dict[str, dict[str, str]] = {}

    def create(body):
        # Paperclip replays the issue it created for a known idempotency key.
        key = body["idempotencyKey"]
        created.setdefault(
            key,
            {
                "id": f"t{len(created)}",
                "projectId": body["projectId"],
                "status": "todo",
            },
        )
        return created[key]

    api = FakeApi(
        {"/api/projects/p": {"leadAgentId": "lead"}, "/api/companies/c/issues": create}
    )
    monkeypatch.setattr(team, "paperclip_owner", lambda directory, managed: api)
    first = sync_review.request(tmp_path, "app", PULL, MAIN, HEAD)
    again = sync_review.request(tmp_path, "app", PULL, MAIN, HEAD)
    other = sync_review.request(tmp_path, "app", PULL, MAIN, "c" * 40)
    assert first is not None
    assert other is not None
    assert first is again
    assert other["id"] != first["id"]
    assert len(created) == 2


def test_no_team_means_no_review_task(tmp_path):
    assert sync_review.request(tmp_path, "app", PULL, MAIN, HEAD) is None


def test_divergence_names_the_sandbox_only_commits(tmp_path, monkeypatch):
    origin = tmp_path / "origin.git"
    work = tmp_path / "work"
    handoff.git(tmp_path, "init", "--bare", "--initial-branch=main", str(origin))
    handoff.git(tmp_path, "init", "--initial-branch=main", str(work))
    for key, value in (("user.name", "Fixture"), ("user.email", "f@example.test")):
        handoff.git(work, "config", key, value)
    handoff.git(work, "commit", "--allow-empty", "-m", "Shared")
    shared = handoff.git(work, "rev-parse", "HEAD")
    handoff.git(work, "commit", "--allow-empty", "-m", "Sandbox-only fix")
    handoff.git(work, "push", str(origin), "main")
    scratch = tmp_path / "scratch"
    handoff.git(tmp_path, "init", "--bare", str(scratch))
    handoff.git(scratch, "fetch", str(origin), f"{shared}:refs/heads/upstream")
    monkeypatch.setattr(forge.Repository, "origin", property(lambda _: str(origin)))
    message = forge.diverged(
        forge.Repository(FakeApi({}), "app", "fixture"), scratch, shared
    )
    assert "has 1 commit(s)" in message
    assert "Sandbox-only fix" in message
    assert "campo sandbox repo export" in message


@pytest.mark.parametrize(
    ("result", "expected"),
    [
        (
            {"review": "pending", "task": "CAM-16"},
            "Paperclip task CAM-16 asks the lead",
        ),
        ({"review": "pending", "task": None}, "Ask a teammate"),
        ({"review": "changes_requested"}, "requested changes"),
    ],
)
def test_host_explains_what_the_sync_waits_for(result, expected):
    message = handoff.waiting("app", {"owner": "campo-team", "number": 7, **result})
    assert expected in message
    assert "campo-team/app PR #7" in message


def test_host_records_the_merged_base(tmp_path, monkeypatch, capsys):
    checkout = tmp_path / "checkout"
    handoff.git(tmp_path, "init", "--initial-branch=main", str(checkout))
    for key, value in (("user.name", "Fixture"), ("user.email", "f@example.test")):
        handoff.git(checkout, "config", key, value)
    handoff.git(checkout, "commit", "--allow-empty", "-m", "Base")
    base = handoff.git(checkout, "rev-parse", "HEAD")
    handoff.git(checkout, "commit", "--allow-empty", "-m", "Update")
    head = handoff.git(checkout, "rev-parse", "HEAD")
    lab = cli.Sandbox("limactl", tmp_path, "campo-fixture")
    lab.state.write_text(json.dumps({"instance_id": "fixture"}))
    lab.repository_state.mkdir()
    record = lab.repository_state / "app.json"
    binding = {"base": base, "operation": "fixture", "ready": True}
    record.write_text(json.dumps({**binding, "pending": head}))
    monkeypatch.setattr(
        lab,
        "repo",
        lambda *args, upload: json.dumps({"head": head, "merged": True, "number": 7}),
    )
    handoff.sync(lab, "app", checkout, head)
    assert json.loads(record.read_text()) == {**binding, "base": head}
    assert f"Updated app on Forgejo main to {head} by merging PR #7." in (
        capsys.readouterr().out
    )
