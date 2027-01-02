"""Read merged review evidence from a stand-in server and a real Git bundle."""

import json
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from urllib.parse import parse_qs, urlsplit

import pytest

from control_plane.clients.forgejo import ForgejoClient
from control_plane.sandbox import publish_evidence as gate
from control_plane.sandbox import publish_plan as plan
from control_plane.sandbox.handoff import git as hgit
from tests.test_sandbox_publish_plan import collect, commit, merge, repos  # noqa: F401


@pytest.mark.parametrize(
    "scenario",
    [
        "unchanged",
        "elsewhere",
        "restored",
        "edited",
        "duplicate",
        "full",
        "partial",
        "deleted",
        "mixed",
    ],
)
def test_presence(repos, scenario):  # noqa: F811
    repo, _, target, _ = repos
    file = repo / "lines"
    middle = "".join(f"{i}\n" for i in range(20))
    if scenario == "duplicate":
        middle = middle.replace("10\n", "B\n")
    before = "a\n" + middle + "b\n"
    after = "A\n" + middle + "B\n"
    file.write_text(before)
    commit(repo, "start")
    file.write_text(after)
    added = repo / "added"
    added.write_text("new")
    source = merge(repo, 2)
    if scenario == "restored":
        file.write_text(before)
        commit(repo, "undo")
    if scenario in {"deleted", "full"}:
        added.unlink()
    file.write_text(
        {
            "elsewhere": after.replace("10", "other"),
            "edited": after.replace("A", "later"),
            "duplicate": after.replace("A", "later").replace("B\n", "", 1),
            "full": before,
            "partial": after.replace("B", "b"),
            "mixed": before.replace("a", "later"),
        }.get(scenario, after)
    )
    later = merge(repo, 3)
    snapshot = collect(repo, target.base)
    history = plan.History(source, target.base)
    history.parent = plan.first_parent(snapshot, history)
    report = plan.Preview(history)
    plan.changes(snapshot, report, target.max_bytes)
    if scenario in {"full", "partial", "deleted", "mixed"}:
        with pytest.raises(gate.Hold):
            gate.presence(snapshot, report)
    else:
        assert gate.presence(snapshot, report) == (
            (later.merge,) if scenario in {"edited", "duplicate"} else ()
        )


@pytest.fixture
def server(repos):  # noqa: F811
    repo, source, target, _ = repos
    snapshot = collect(repo, target.base)
    now = datetime(2026, 1, 1, tzinfo=UTC)
    rules = gate.parse_config(
        {"repository": "team/repo", "reviewers": ["reader"], "verifier": "checker"}
    )
    pull = {
        "number": 1,
        "merged": True,
        "merged_at": now.isoformat(),
        "merged_by": {"login": "merger"},
        "user": {"login": "author"},
        "head": {"sha": source.head},
        "base": {"ref": "main", "repo": {"full_name": rules.repository}},
        "merge_commit_sha": source.merge,
    }
    approval = {
        "id": 1,
        "user": {"login": "reader"},
        "state": "APPROVED",
        "stale": False,
        "dismissed": False,
        "commit_id": source.head,
        "submitted_at": (now - timedelta(seconds=1)).isoformat(),
    }
    reviews = [approval]
    checks = {
        sha: [
            {
                "id": 1,
                "context": "campo/check",
                "status": "success",
                "url": f"https://example.test/api/v1/repos/team/repo/statuses/{sha}",
                "creator": {"login": "checker"},
            }
        ]
        for sha in (source.head, source.merge)
    }
    routes = {
        "pulls/1": pull,
        "branches/main": {"commit": {"id": source.merge}},
        "pulls/1/reviews": reviews,
        **{f"commits/{sha}/statuses": rows for sha, rows in checks.items()},
    }

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            url = urlsplit(self.path)
            data = routes[url.path.removeprefix("/api/v1/repos/team/repo/")]
            self.send_response(200)
            if isinstance(data, list):
                self.send_header("X-Total-Count", str(len(data)))
                page = int(parse_qs(url.query)["page"][0])
                data = data[page - 1 : page]
            self.end_headers()
            self.wfile.write(json.dumps(data).encode())

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as http:
        thread = Thread(target=http.serve_forever, args=(0.01,))
        thread.start()
        client = ForgejoClient(f"http://127.0.0.1:{http.server_port}", "fixture")

        def run(hours=0):
            return gate.evidence(
                client,
                rules,
                snapshot,
                plan.History(source, target.base),
                now + timedelta(hours=hours),
            )

        try:
            yield run, pull, reviews, list(checks.values())
        finally:
            http.shutdown()
            thread.join()


def test_checks(server):
    run, _, _, (head, merge_rows) = server
    assert run() == gate.Evidence()
    result = merge_rows.pop()
    assert run(5).wait
    assert not run(5).hold
    assert run(6).hold
    merge_rows.append(dict(result, status="pending"))
    assert run().wait
    head[0]["status"] = "error"
    assert run().hold
    head[0]["status"] = "success"
    merge_rows.append(dict(result, id=2))
    assert run(7) == gate.Evidence()
    merge_rows[-1]["url"] = head[0]["url"]
    assert run().hold
    merge_rows[-1]["url"] = result["url"]
    merge_rows[-1]["creator"] = {"login": "other"}
    assert run().hold


def test_approvals(server):
    run, pull, reviews, _ = server
    approval = reviews[0]
    for change in (
        {"stale": True},
        {"dismissed": True},
        {"user": None},
        {"user": {"login": "other"}},
        {"commit_id": "a" * 40},
        {"submitted_at": pull["merged_at"]},
    ):
        reviews[0] = {**approval, **change}
        assert run().hold
    reviews[0] = approval
    reviews.append(
        dict(
            approval, id=2, state="REQUEST_CHANGES", submitted_at="2026-01-02T00:00:00Z"
        )
    )
    assert "change request" in run(48).hold
    reviews.pop()
    pull["user"] = approval["user"]
    assert run().hold
    pull["merged"] = False
    assert "merge" in run().hold


_GAP = "".join(f"{number}\n" for number in range(1, 21))


@pytest.mark.parametrize(
    ("before", "later_text", "suffix", "holds"),
    [
        (
            "a\nb\n",
            "later\nB\n",
            "",
            False,
        ),  # edit only: first line edited, second kept
        ("a\nb\n", "later\x00\nB\n", "", True),
        ("a\nb\n", "A\nlater\n", "", False),
        ("a\nb\n", "later\nunrelated\n", "", True),
        ("a\nb\n", "later\nB\n", "b\n", True),
        ("a\nb\n", "later\n", "", True),  # edit beside a deletion
        ("a\nb\n", "later\nb\n", "", True),  # edit plus revert: second line restored
        ("a\n", "later\n", "unrelated\n", True),
        ("a\nb\n", "a\nb\n", "", True),  # pure revert of adjacent lines
    ],
)
def test_presence_adjacent(repos, before, later_text, suffix, holds):  # noqa: F811
    # Adjacent lines merge into one conflict hunk, so -X ours returns main's
    # tree for both an edit and a partial revert; presence must use the
    # merge..main diff, not the -X ours result, to tell them apart.
    repo, _, target, _ = repos
    (repo / "lines").write_text(before + _GAP)
    commit(repo, "start")
    (repo / "lines").write_text("A\nB\n" + _GAP)
    source = merge(repo, 2)
    (repo / "lines").write_text(later_text + _GAP + suffix)
    later = merge(repo, 3)
    snapshot = collect(repo, target.base)
    history = plan.History(source, target.base)
    history.parent = plan.first_parent(snapshot, history)
    report = plan.Preview(history)
    plan.changes(snapshot, report, target.max_bytes)
    hgit(snapshot, "config", "diff.interHunkContext", "30")
    if holds:
        with pytest.raises(gate.Hold):
            gate.presence(snapshot, report)
    else:
        assert gate.presence(snapshot, report) == (later.merge,)


def test_parse_config_wait():
    base = {"repository": "team/repo", "reviewers": ["reader"], "verifier": "checker"}
    assert gate.parse_config(base).wait == timedelta(hours=6)
    assert gate.parse_config({**base, "wait_hours": 8760}).wait == timedelta(hours=8760)
    for bad in (-1, True, 8761, 10**30, 1.5, "6"):
        with pytest.raises(ValueError, match="number of hours"):
            gate.parse_config({**base, "wait_hours": bad})


def test_older_change_request_unresolved_and_superseded(server):
    run, pull, reviews, _ = server
    approval = reviews[0]
    older = {
        **approval,
        "id": 10,
        "state": "REQUEST_CHANGES",
        "commit_id": "a" * 40,
        "submitted_at": (
            datetime.fromisoformat(pull["merged_at"]) - timedelta(seconds=10)
        ).isoformat(),
    }
    # Newer APPROVED on source.head clears an older REQUEST_CHANGES by the same reviewer.
    reviews.append(older)
    assert run() == gate.Evidence()
    # Unresolved older REQUEST_CHANGES from a different reviewer still holds.
    reviews[-1] = {**older, "user": {"login": "other-reviewer"}}
    assert "another head" in run().hold
    # A newer REQUEST_CHANGES on an older head from the approving reviewer also holds.
    reviews[-1] = {
        **older,
        "id": 11,
        "submitted_at": pull["merged_at"],
    }
    assert "another head" in run().hold
    # Forgejo marks older reviews stale on push without dismissing them; an older
    # stale REQUEST_CHANGES must still hold until cleared by a newer live approval.
    reviews[-1] = {
        **older,
        "id": 12,
        "stale": True,
        "dismissed": False,
        "user": {"login": "other-reviewer"},
    }
    assert "another head" in run().hold
    # A dismissed older REQUEST_CHANGES does not hold.
    reviews[-1] = {
        **older,
        "id": 13,
        "stale": True,
        "dismissed": True,
        "user": {"login": "other-reviewer"},
    }
    assert run() == gate.Evidence()


def test_presence_conflicting_non_merge_commit(repos):  # noqa: F811
    repo, _, target, _ = repos
    file = repo / "lines"
    file.write_text("a\n" + _GAP)
    commit(repo, "start")
    file.write_text("A\n" + _GAP)
    source = merge(repo, 2)
    file.write_text("later\n" + _GAP)
    direct = commit(repo, "direct edit on main")
    snapshot = collect(repo, target.base)
    history = plan.History(source, target.base)
    history.parent = plan.first_parent(snapshot, history)
    report = plan.Preview(history)
    plan.changes(snapshot, report, target.max_bytes)
    assert gate.presence(snapshot, report) == (direct,)


def test_gated_path_requires_owner_approval(repos):  # noqa: F811
    repo, _, target, _ = repos
    (repo / "pyproject.toml").write_text("[project]\nname = 'x'\n")
    source = merge(repo, 2)
    snapshot = collect(repo, target.base)
    history = plan.History(source, target.base)
    history.parent = plan.first_parent(snapshot, history)
    report = plan.Preview(history)
    plan.changes(snapshot, report, target.max_bytes)
    now = datetime(2026, 1, 1, tzinfo=UTC)
    rules = gate.parse_config(
        {
            "repository": "team/repo",
            "reviewers": ["reader"],
            "verifier": "checker",
        }
    )
    pull = {
        "number": 2,
        "merged": True,
        "merged_at": now.isoformat(),
        "merged_by": {"login": "merger"},
        "user": {"login": "author"},
    }
    reader_approval = {
        "id": 1,
        "user": {"login": "reader"},
        "state": "APPROVED",
        "stale": False,
        "dismissed": False,
        "commit_id": source.head,
        "submitted_at": (now - timedelta(seconds=1)).isoformat(),
    }
    with pytest.raises(gate.Hold, match="owner approval"):
        gate.verify_reviews(pull, [reader_approval], rules, report)
    owner_approval = {
        **reader_approval,
        "id": 2,
        "user": {"login": "owner"},
    }
    assert (
        gate.verify_reviews(pull, [reader_approval, owner_approval], rules, report)
        == now
    )


def test_modified_merge_commit_tree_holds(repos):  # noqa: F811
    repo, _, target, _ = repos
    hgit(repo, "switch", "-c", "topic-evil")
    (repo / "topic-file").write_text("expected")
    hgit(repo, "add", "topic-file")
    hgit(repo, "commit", "-m", "topic change")
    head = hgit(repo, "rev-parse", "HEAD")
    hgit(repo, "switch", "main")
    hgit(repo, "merge", "--no-ff", "--no-commit", "topic-evil")
    (repo / "extra").write_text("sneaked into merge")
    hgit(repo, "add", "extra")
    hgit(
        repo,
        "commit",
        "-m",
        "Merge pull request 'Add topic file' (#9) from topic-evil into main",
    )
    bad_merge = hgit(repo, "rev-parse", "HEAD")
    snapshot = collect(repo, target.base)
    bad_source = plan.Source(
        number=9,
        merge=bad_merge,
        head=head,
        title="Add topic file",
        issue=9,
        description="Part of #9",
    )
    result = gate.evidence(
        ForgejoClient("http://127.0.0.1:1", "unused"),
        gate.parse_config(
            {"repository": "team/repo", "reviewers": ["reader"], "verifier": "checker"}
        ),
        snapshot,
        plan.History(bad_source, target.base),
        datetime(2026, 1, 1, tzinfo=UTC),
    )
    assert "automatic merge" in result.hold
