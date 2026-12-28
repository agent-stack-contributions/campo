"""Live sandbox collector: paginated reads, runs-only issues, cost separation."""

import json
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from control_plane.advisory.collect import (
    PAGE_LIMIT,
    Readers,
    collect_bundles,
    read_token,
)
from control_plane.advisory.scorecard import aggregate, render_table

NOW = datetime.fromisoformat("2026-12-10T12:00:00Z")
AGENT = "00000000-0000-4000-8000-000000000001"
LOGIN = "pc-" + AGENT.replace("-", "")
REPO = Path(__file__).resolve().parents[1]


def ago(days=0):
    return (NOW - timedelta(days=days)).isoformat()


class FakePaperclip:
    """In-memory Paperclip with real pagination over issues, runs and comments."""

    def __init__(self, issues, runs, comments, agents):
        self.issues = issues
        self.runs = runs
        self.comments = comments
        self.agents = agents
        self.issue_calls = 0

    def _page(self, rows, page, limit):
        start = (page - 1) * limit
        return rows[start : start + limit]

    def list_issues(self, page, limit):
        self.issue_calls += 1
        return self._page(self.issues, page, limit)

    def list_agents(self, page, limit):
        return self._page(self.agents, page, limit)

    def list_runs(self, page, limit):
        return self._page(self.runs, page, limit)

    def list_comments(self, issue_id, page, limit):
        return self._page(self.comments.get(issue_id, []), page, limit)


class FakeForgejo:
    def __init__(self, pulls, reviews, statuses):
        self.pulls = pulls
        self.reviews = reviews
        self.statuses = statuses

    def get_pull(self, number):
        return self.pulls.get(number, {})

    def list_reviews(self, number, page, limit):
        rows = self.reviews.get(number, [])
        start = (page - 1) * limit
        return rows[start : start + limit]

    def get_status(self, sha):
        return self.statuses.get(sha)


def agent_record(identity="synthetic", model="model-x"):
    return {
        "id": AGENT,
        "metadata": {
            "campoIdentity": identity,
            "campoRole": "qa",
            "campoModel": model,
        },
    }


def issue(identifier, status="done", **extra):
    base = {
        "id": "id-" + identifier,
        "identifier": identifier,
        "title": "Task " + identifier,
        "status": status,
        "startedAt": ago(30),
        "completedAt": ago(20),
    }
    return base | extra


def pr_comment(number):
    return {"body": f"Shipped as PR #{number}.", "created_at": ago(21)}


def run(issue_id="id-SYN-1", **fields):
    base = {
        "agentId": AGENT,
        "issueId": issue_id,
        "createdAt": ago(21),
        "usageJson": {"model": "model-x"},
    }
    return base | fields


def pull(number, *, merged=True, model_head="headsha", base_sha="basesha"):
    return {
        "number": number,
        "user": {"login": LOGIN},
        "created_at": ago(30),
        "merged": merged,
        "merged_at": ago(20) if merged else None,
        "closed_at": None if merged else ago(20),
        "state": "open" if merged else "closed",
        "head": {"sha": model_head},
        "base": {"sha": base_sha},
        "merge_base": base_sha,
        "labels": [],
    }


def combined(state):
    return {
        "statuses": [{"context": "campo/check", "status": state, "created_at": ago(21)}]
    }


def readers(paperclip, forgejo):
    return Readers(
        paperclip.list_issues,
        paperclip.list_agents,
        paperclip.list_runs,
        paperclip.list_comments,
        forgejo.get_pull,
        forgejo.list_reviews,
        forgejo.get_status,
    )


def by_identity(report, name="synthetic"):
    return next(row for row in report["by_identity"] if row["name"] == name)


def test_paginates_issues_beyond_one_page():
    # 2.5 pages at PAGE_LIMIT forces a second and third fetch.
    total = PAGE_LIMIT * 2 + 5
    issues = [issue(f"SYN-{i}") for i in range(total)]
    pc = FakePaperclip(issues, [], {}, [agent_record()])
    bundles = collect_bundles(readers(pc, FakeForgejo({}, {}, {})), limit=PAGE_LIMIT)
    assert len(bundles) == total
    assert pc.issue_calls == 3


def test_runs_only_issue_without_pull_contributes_cost():
    expensive = run(billingMode="api", costUsd="3.00")
    pc = FakePaperclip([issue("SYN-1")], [expensive], {}, [agent_record()])
    bundles = collect_bundles(readers(pc, FakeForgejo({}, {}, {})))
    assert "pull" not in bundles[0]
    report = aggregate(bundles, as_of=NOW)
    row = by_identity(report)
    assert row["delivered"] == 0  # no delivery quality without a pull
    assert row["runs_total"] == 1
    assert str(row["marginal_cost_usd"]) == "3.00"


def test_end_to_end_cost_separation_through_aggregate_and_table():
    runs = [
        run(billingMode="api", costUsd="1.00"),
        run(billingMode="local_metered", costUsd="0.50"),
        run(costStatus="unpriced", costUsd="0"),
    ]
    reviews = {
        1: [{"state": "APPROVED", "user": {"login": "rev"}, "submitted_at": ago(21)}]
    }
    statuses = {"headsha": combined("success"), "basesha": combined("success")}
    pc = FakePaperclip(
        [issue("SYN-1")], runs, {"id-SYN-1": [pr_comment(1)]}, [agent_record()]
    )
    bundles = collect_bundles(readers(pc, FakeForgejo({1: pull(1)}, reviews, statuses)))
    report = aggregate(bundles, as_of=NOW)
    row = by_identity(report)
    breakdown = row["billing_breakdown"]
    assert breakdown["api"] == "1.00"
    assert breakdown["local_metered"] == "0.50"
    assert breakdown["subscription"] == "0"
    # Marginal cost sums api + local_metered only, never subscription.
    assert str(row["marginal_cost_usd"]) == "1.50"
    assert row["accepted"] == 1
    table = render_table(report)
    assert "Marginal USD" in table
    assert "synthetic" in table


def test_missing_paperclip_token_raises_without_leaking_value(monkeypatch):
    monkeypatch.delenv("PAPERCLIP_API_KEY", raising=False)
    with pytest.raises(ValueError, match="PAPERCLIP_API_KEY"):
        read_token("PAPERCLIP_API_KEY", None)


def test_token_file_is_preferred_over_environment(tmp_path, monkeypatch):
    monkeypatch.setenv("PAPERCLIP_API_KEY", "from-env")
    path = tmp_path / "token"
    path.write_text("from-file\n", encoding="utf-8")
    assert read_token("PAPERCLIP_API_KEY", path) == "from-file"


def test_malformed_page_response_raises():
    pc = FakePaperclip([issue("SYN-1")], {}, {}, [agent_record()])
    broken = Readers(
        lambda page, limit: {"not": "a list"},
        pc.list_agents,
        pc.list_runs,
        pc.list_comments,
        lambda number: {},
        lambda number, page, limit: [],
        lambda sha: None,
    )
    with pytest.raises(ValueError, match="list"):
        collect_bundles(broken)


def test_page_cap_raises_instead_of_looping():
    full = [{"id": f"i-{i}", "identifier": f"S-{i}"} for i in range(PAGE_LIMIT)]
    pc = FakePaperclip(full, {}, {}, [agent_record()])
    with pytest.raises(ValueError, match="page cap"):
        collect_bundles(readers(pc, FakeForgejo({}, {}, {})), max_pages=1)


def test_cli_main_collects_saves_and_prints(tmp_path, monkeypatch, capsys):
    import control_plane.advisory.collect as collect

    runs = [run(billingMode="api", costUsd="2.00")]
    pc = FakePaperclip([issue("SYN-1")], runs, {}, [agent_record()])
    monkeypatch.setattr(
        collect, "live_readers", lambda settings: readers(pc, FakeForgejo({}, {}, {}))
    )
    monkeypatch.setenv("PAPERCLIP_API_KEY", "secret-paperclip")
    monkeypatch.setenv("CAMPO_GIT_TOKEN", "secret-git")
    out = tmp_path / "bundles.json"
    collect.main(
        [
            "--paperclip-url",
            "http://paperclip.invalid",
            "--git-url",
            "http://forgejo.invalid",
            "--company-id",
            "co",
            "--repository",
            "campo-team/campo",
            "--as-of",
            NOW.isoformat(),
            "--out",
            str(out),
            "--format",
            "json",
        ]
    )
    printed = capsys.readouterr().out
    assert "secret-paperclip" not in printed
    assert "secret-git" not in printed
    saved = json.loads(out.read_text(encoding="utf-8"))
    assert saved[0]["issue"]["identifier"] == "SYN-1"
    assert "by_identity" in json.loads(printed)


def test_cli_main_reports_missing_credentials(monkeypatch):
    import control_plane.advisory.collect as collect

    monkeypatch.delenv("PAPERCLIP_API_KEY", raising=False)
    monkeypatch.delenv("CAMPO_GIT_TOKEN", raising=False)
    monkeypatch.delenv("CAMPO_FORGEJO_TOKEN", raising=False)
    with pytest.raises(SystemExit) as exit_info:
        collect.main(
            [
                "--paperclip-url",
                "http://x",
                "--git-url",
                "http://y",
                "--company-id",
                "co",
            ]
        )
    assert exit_info.value.code == 2


def test_runs_matched_from_context_snapshot_and_ledger_scope():
    import control_plane.advisory.collect as collect

    readers = collect.Readers(
        list_issues=lambda page, _limit: (
            [{"id": "i-1", "identifier": "SYN-10", "title": "Task", "status": "done"}]
            if page == 1
            else []
        ),
        list_agents=lambda page, _limit: (
            [{"id": "a-1", "metadata": {"campoIdentity": "nora"}}] if page == 1 else []
        ),
        list_runs=lambda page, _limit: (
            [
                {
                    "id": "r-1",
                    "agentId": "a-1",
                    "status": "succeeded",
                    "contextSnapshot": {"issueId": "i-1"},
                    "costUsd": "0.10",
                },
                {
                    "id": "r-2",
                    "agentId": "a-1",
                    "status": "succeeded",
                    "usageJson": {"ledgerScope": {"issueId": "i-1"}},
                    "costUsd": "0.20",
                },
            ]
            if page == 1
            else []
        ),
        list_comments=lambda _iid, _page, _limit: [],
        get_pull=lambda _n: {},
        list_reviews=lambda _n, _page, _limit: [],
        get_status=lambda _sha: {},
    )
    bundles = collect.collect_bundles(readers)
    assert len(bundles) == 1
    assert len(bundles[0]["runs"]) == 2


def test_live_readers_filters_statuses_dedups_repeats_and_caps_unpaged(monkeypatch):
    import control_plane.advisory.collect as collect
    import control_plane.clients.forgejo as forgejo_mod
    import control_plane.clients.paperclip as paperclip_mod

    seen_paths: list[str] = []

    responses = {
        "status=done": [{"id": "i-done", "identifier": "SYN-1", "status": "done"}],
        "status=in_progress": [
            {"id": "i-prog", "identifier": "SYN-2", "status": "in_progress"}
        ],
        "/agents": [{"id": "a-1", "metadata": {"campoIdentity": "nora"}}],
        "/heartbeat-runs?": [{"id": "r-1", "agentId": "a-1", "issueId": "i-done"}],
        "/comments?": [{"body": "Opened PR #7"}],
    }

    class FakePaperclip:
        def __init__(self, url: str, token: str, timeout: int = 60) -> None:
            del url, token, timeout

        def call(self, path: str) -> object:
            seen_paths.append(path)
            for needle, payload in responses.items():
                if needle in path:
                    return payload
            return []

    class FakeForgejo:
        def __init__(self, url: str, token: str, timeout: int = 60) -> None:
            del url, token, timeout

        def call(self, path: str) -> object:
            seen_paths.append(path)
            return {"number": 7} if "/pulls/7" in path else {"statuses": []}

    monkeypatch.setattr(paperclip_mod, "PaperclipClient", FakePaperclip)
    monkeypatch.setattr(forgejo_mod, "ForgejoClient", FakeForgejo)
    monkeypatch.setattr(
        forgejo_mod,
        "paginate",
        lambda _client, _path, limit=100: [{"id": 1, "state": "APPROVED"}],
    )

    readers = collect.live_readers(
        collect.LiveSettings("http://pc", "tok-p", "co-1", "o/r", "http://fg", "tok-f")
    )
    assert [r["id"] for r in readers.list_issues(1, 100)] == ["i-done", "i-prog"]
    assert readers.list_issues(2, 100) == []
    assert any("status=done" in p for p in seen_paths)
    assert any("status=in_progress" in p for p in seen_paths)
    assert len(readers.list_agents(1, 100)) == 1
    assert readers.list_agents(2, 100) == []
    assert len(readers.list_runs(1, 100)) == 1
    assert readers.list_runs(2, 100) == []
    assert len(readers.list_comments("i-done", 1, 100)) == 1
    assert readers.list_comments("i-done", 2, 100) == []
    assert len(readers.list_reviews(7, 1, 100)) == 1
    assert readers.list_reviews(7, 2, 100) == []


def test_cli_main_distinguishes_collection_oserror_from_missing_credentials(
    monkeypatch, capsys
):
    import control_plane.advisory.collect as collect

    monkeypatch.setenv("PAPERCLIP_API_KEY", "secret-p")
    monkeypatch.setenv("CAMPO_GIT_TOKEN", "secret-f")

    def boom(_readers, *, runs_only):
        assert not runs_only
        raise OSError("connection refused")

    monkeypatch.setattr(collect, "collect_bundles", boom)
    with pytest.raises(SystemExit) as exit_info:
        collect.main(
            [
                "--paperclip-url",
                "http://x",
                "--git-url",
                "http://y",
                "--company-id",
                "co",
            ]
        )
    assert exit_info.value.code == 1
    err = capsys.readouterr().err
    assert "collection_failed" in err
    assert "credential_unavailable" not in err


def test_cli_main_publish_scores_writes_valid_snapshot(tmp_path, monkeypatch):
    import control_plane.advisory.collect as collect
    from control_plane import identity_score

    pc = FakePaperclip(
        [issue("SYN-1")], [run(billingMode="api", costUsd="2.00")], {}, [agent_record()]
    )
    monkeypatch.setenv("PAPERCLIP_API_KEY", "secret-p")
    monkeypatch.setenv("CAMPO_GIT_TOKEN", "secret-f")
    monkeypatch.setattr(
        collect, "live_readers", lambda _s: readers(pc, FakeForgejo({}, {}, {}))
    )
    score_dir = tmp_path / "scores"
    score_dir.mkdir()
    collect.main(
        [
            "--paperclip-url",
            "http://x",
            "--git-url",
            "http://y",
            "--company-id",
            "co",
            "--as-of",
            NOW.isoformat(),
            "--publish-scores",
            str(score_dir),
            "--format",
            "json",
        ]
    )
    snap = identity_score.read(score_dir / identity_score.FILENAME, NOW)
    assert snap.status == "ok"


def test_cli_main_publish_scores_skips_publish_on_page_cap(tmp_path, monkeypatch):
    import control_plane.advisory.collect as collect
    from control_plane import identity_score

    monkeypatch.setenv("PAPERCLIP_API_KEY", "secret-p")
    monkeypatch.setenv("CAMPO_GIT_TOKEN", "secret-f")

    def partial(_readers, *, runs_only):
        assert not runs_only
        raise ValueError("page cap exceeded before the collection ended")

    monkeypatch.setattr(collect, "collect_bundles", partial)
    score_dir = tmp_path / "scores"
    score_dir.mkdir()
    with pytest.raises(SystemExit) as exit_info:
        collect.main(
            [
                "--paperclip-url",
                "http://x",
                "--git-url",
                "http://y",
                "--company-id",
                "co",
                "--publish-scores",
                str(score_dir),
            ]
        )
    assert exit_info.value.code == 2
    assert not (score_dir / identity_score.FILENAME).exists()
