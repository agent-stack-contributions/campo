"""Tests for pluggable Git host providers (`control_plane.git_provider`)."""

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from control_plane.advisory import collect
from control_plane.clients.http import PageCapExceeded, Response
from control_plane.delivery import pool, reconcile, states
from control_plane.git_provider import (
    GITHUB_DEFAULT_ORIGIN,
    ForgejoProvider,
    GitHubProvider,
    GitProvider,
    create_provider,
    provider_from_cli,
    register_provider,
    resolve_token,
    supported_providers,
)


class FakeJsonClient:
    """In-memory stand-in for `control_plane.clients.http.JsonClient`."""

    def __init__(
        self, responses: dict[str, Response], origin: str = GITHUB_DEFAULT_ORIGIN
    ) -> None:
        self.origin = origin
        self.responses = responses
        self.paths: list[str] = []

    def request(self, method: str, path: str, body: Any = None) -> Response:
        assert method == "GET"
        assert body is None
        self.paths.append(path)
        if path not in self.responses:
            return Response(404, None, {})
        return self.responses[path]

    def call(self, path: str, body: Any = None, method: str | None = None) -> Any:
        resp = self.request(method or "GET", path, body)
        if not 200 <= resp.status < 300:
            raise RuntimeError(f"HTTP {resp.status} for {path}")
        return resp.data


def test_registry_supports_built_ins_and_custom_provider(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import control_plane.git_provider.protocol as proto

    monkeypatch.setattr(proto, "_REGISTRY", dict(proto._REGISTRY))
    assert "forgejo" in supported_providers()
    assert "github" in supported_providers()

    class CustomProvider(ForgejoProvider):
        pass

    register_provider("custom-host", CustomProvider)
    instance = create_provider("custom-host", "https://git.internal.test", "tok")
    assert isinstance(instance, CustomProvider)
    assert isinstance(instance, GitProvider)

    with pytest.raises(ValueError, match="unsupported git_provider"):
        create_provider("unknown-provider", "https://example.test", "tok")


def test_github_provider_paginates_and_normalizes_reviews_and_checks() -> None:
    sha = "a" * 40
    client = FakeJsonClient(
        {
            "/repos/acme/app/pulls?state=open&per_page=100": Response(
                200,
                [{"number": 11, "head": {"sha": sha}}],
                {
                    "link": (
                        "<https://api.github.com/repos/acme/app/pulls"
                        '?state=open&per_page=100&page=2>; rel="next"'
                    )
                },
            ),
            "/repos/acme/app/pulls?state=open&per_page=100&page=2": Response(
                200,
                [{"number": 12, "head": {"sha": "b" * 40}}],
                {},
            ),
            "/repos/acme/app/pulls/11/reviews?per_page=100": Response(
                200,
                [
                    {
                        "id": 1,
                        "state": "CHANGES_REQUESTED",
                        "commit_id": sha,
                        "user": {"login": "reviewer-a"},
                        "submitted_at": "2026-12-16T10:00:00Z",
                    },
                    {
                        "id": 2,
                        "state": "COMMENTED",
                        "commit_id": sha,
                        "user": {"login": "reviewer-b"},
                    },
                    {
                        "id": 3,
                        "state": "DISMISSED",
                        "commit_id": sha,
                        "user": {"login": "reviewer-c"},
                    },
                ],
                {},
            ),
            f"/repos/acme/app/commits/{sha}/status": Response(
                200,
                {
                    "statuses": [
                        {
                            "context": "campo/docs",
                            "state": "success",
                            "created_at": "2026-12-16T10:01:00Z",
                        }
                    ]
                },
                {},
            ),
            f"/repos/acme/app/commits/{sha}/check-runs?per_page=100": Response(
                200,
                {
                    "check_runs": [
                        {
                            "name": "campo/check",
                            "status": "completed",
                            "conclusion": "failure",
                            "completed_at": "2026-12-16T10:02:00Z",
                        },
                        {
                            "name": "build",
                            "status": "in_progress",
                            "conclusion": None,
                            "started_at": "2026-12-16T10:02:30Z",
                        },
                        {
                            "name": "optional",
                            "status": "completed",
                            "conclusion": "skipped",
                            "completed_at": "2026-12-16T10:02:40Z",
                        },
                        {
                            "name": "cancelled-job",
                            "status": "completed",
                            "conclusion": "cancelled",
                            "completed_at": "2026-12-16T10:02:50Z",
                        },
                    ]
                },
                {},
            ),
            "/repos/acme/app/pulls/11/files?per_page=100": Response(
                200, [{"filename": "control_plane/host/cli.py"}], {}
            ),
        }
    )
    provider = GitHubProvider(client=client)  # type: ignore[arg-type]

    pulls = provider.list_open_pulls("acme", "app")
    assert [p["number"] for p in pulls] == [11, 12]

    reviews = provider.list_reviews("acme", "app", 11)
    assert reviews[0]["state"] == "REQUEST_CHANGES"
    assert reviews[0]["dismissed"] is False
    assert reviews[1]["state"] == "COMMENT"
    assert reviews[2]["dismissed"] is True

    combined = provider.get_combined_status("acme", "app", sha)
    by_ctx = {row["context"]: row["status"] for row in combined["statuses"]}
    assert by_ctx == {
        "campo/docs": "success",
        "campo/check": "failure",
        "build": "pending",
        "optional": "success",
        "cancelled-job": "error",
    }
    assert provider.list_files("acme", "app", 11) == [
        {"filename": "control_plane/host/cli.py"}
    ]


def test_github_provider_rejects_cross_origin_link_and_enforces_page_cap() -> None:
    cross_origin = FakeJsonClient(
        {
            "/repos/acme/app/pulls?state=open&per_page=100": Response(
                200,
                [{"number": 1}],
                {"link": '<https://evil.example/steal?page=2>; rel="next"'},
            )
        }
    )
    provider = GitHubProvider(client=cross_origin)  # type: ignore[arg-type]
    with pytest.raises(RuntimeError, match="different origin"):
        provider.list_open_pulls("acme", "app")

    looping = FakeJsonClient(
        {
            "/repos/acme/app/pulls?state=open&per_page=100": Response(
                200,
                [{"number": 1}],
                {
                    "link": (
                        "<https://api.github.com/repos/acme/app/pulls"
                        '?state=open&per_page=100>; rel="next"'
                    )
                },
            )
        }
    )
    capped = GitHubProvider(client=looping, max_pages=2)  # type: ignore[arg-type]
    with pytest.raises(PageCapExceeded):
        capped.list_open_pulls("acme", "app")


@pytest.mark.parametrize(
    ("reviewer", "review", "conclusion", "expected"),
    [
        ("bob", "CHANGES_REQUESTED", "success", states.CHANGES_REQUESTED),
        ("", "", "success", "open"),
        ("alice", "APPROVED", "success", "open"),
        ("bob", "DISMISSED", "success", "open"),
        ("bob", "APPROVED", "cancelled", states.CHECK_FAILED),
        ("bob", "APPROVED", "failure", states.CHECK_FAILED),
        ("bob", "APPROVED", "success", states.APPROVED),
    ],
)
def test_delivery_reconcile_runs_directly_on_github_provider(
    reviewer: str, review: str, conclusion: str, expected: str
) -> None:
    sha = "c" * 40
    client = FakeJsonClient(
        {
            "/repos/acme/app/pulls?state=open&per_page=100": Response(
                200,
                [
                    {
                        "number": 42,
                        "title": "Add connected host mode",
                        "state": "open",
                        "draft": False,
                        "user": {"login": "alice"},
                        "head": {"sha": sha, "ref": "feat/host"},
                        "base": {"sha": "d" * 40},
                        "updated_at": "2026-12-16T12:00:00Z",
                    }
                ],
                {},
            ),
            "/repos/acme/app/pulls/42/reviews?per_page=100": Response(
                200,
                [
                    {
                        "id": 99,
                        "state": review,
                        "commit_id": sha,
                        "user": {"login": reviewer},
                        "submitted_at": "2026-12-16T12:05:00Z",
                    }
                ]
                if review
                else [],
                {},
            ),
            f"/repos/acme/app/commits/{sha}/status": Response(
                200, {"statuses": []}, {}
            ),
            f"/repos/acme/app/commits/{sha}/check-runs?per_page=100": Response(
                200,
                {
                    "check_runs": [
                        {
                            "name": "campo/check",
                            "status": "completed",
                            "conclusion": conclusion,
                            "completed_at": "2026-12-16T12:04:00Z",
                        }
                    ]
                },
                {},
            ),
        }
    )
    provider = GitHubProvider(client=client)  # type: ignore[arg-type]
    sent: list[dict[str, Any]] = []

    def fake_paperclip(
        path: str, body: dict[str, Any] | None = None, method: str | None = None
    ) -> Any:
        if body:
            sent.append(body)
        if path.endswith("/comments") and body is None:
            return []
        if path.endswith("/issues") and body is not None:
            return {"id": "iss-42", "projectId": "proj-1", **body}
        return []

    target = reconcile.Target(
        "acme/app",
        "co-1",
        "proj-1",
        "qa",
        lead="lead-1",
        roster=pool.Roster("qa", members=("rev-1",), ranked=("rev-1",)),
    )
    now = datetime(2026, 12, 16, 12, 10, tzinfo=UTC)
    result = reconcile.reconcile(provider, fake_paperclip, target, now)
    assert result == {f"PR-42@{sha}": expected}
    assert not any("/files" in path for path in client.paths)
    assert "campo-merge" not in str(sent)
    assert "export" not in str(sent)
    assert ("GitHub enforces" in str(sent)) == (expected == states.APPROVED)
    if expected == "open":
        assert any(
            row.get("assigneeAgentId") == "rev-1"
            and "gh pr review" in row["description"]
            for row in sent
        )
    if expected == states.CHANGES_REQUESTED:
        assert any("Changes requested" in row.get("body", "") for row in sent)


def test_provider_from_cli_and_resolve_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("CAMPO_GIT_TOKEN", raising=False)
    monkeypatch.delenv("CAMPO_FORGEJO_TOKEN", raising=False)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)

    assert resolve_token("github") == ""
    with pytest.raises(ValueError, match="CAMPO_GIT_TOKEN"):
        resolve_token("forgejo")
    with pytest.raises(ValueError, match="--git-url is required"):
        provider_from_cli("forgejo")

    monkeypatch.setenv("GITHUB_TOKEN", "gh-tok")
    monkeypatch.setenv("CAMPO_GIT_TOKEN", "unified-tok")
    assert resolve_token("github") == "unified-tok"

    token_file = tmp_path / "git.token"
    token_file.write_text("file-tok\n", encoding="utf-8")
    provider = provider_from_cli(
        "forgejo", "http://forgejo.invalid:3000", token_file=token_file
    )
    assert isinstance(provider, ForgejoProvider)
    assert provider.client.headers["Authorization"] == "token file-tok"


def test_advisory_collect_live_readers_with_github_provider(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import control_plane.clients.paperclip as paperclip_mod

    sha = "e" * 40

    class FakePaperclip:
        def __init__(self, url: str, token: str, timeout: int = 60) -> None:
            del url, token, timeout

        def call(self, path: str) -> Any:
            if "status=done" in path:
                return [{"id": "iss-1", "identifier": "HOST-1", "status": "done"}]
            if "/agents" in path:
                return [{"id": "ag-1", "metadata": {"campoIdentity": "nora"}}]
            if "/comments" in path:
                return [{"body": "Opened PR #5"}]
            return []

    gh_client = FakeJsonClient(
        {
            "/repos/acme/app/pulls/5": Response(
                200,
                {
                    "number": 5,
                    "head": {"sha": sha},
                    "base": {"sha": "f" * 40},
                    "labels": [{"name": "core"}],
                },
                {},
            ),
            "/repos/acme/app/pulls/5/reviews?per_page=100": Response(
                200,
                [
                    {
                        "id": 7,
                        "state": "APPROVED",
                        "commit_id": sha,
                        "user": {"login": "rev"},
                    }
                ],
                {},
            ),
            f"/repos/acme/app/commits/{sha}/status": Response(
                200, {"statuses": []}, {}
            ),
            f"/repos/acme/app/commits/{sha}/check-runs?per_page=100": Response(
                200,
                {
                    "check_runs": [
                        {
                            "name": "campo/check",
                            "status": "completed",
                            "conclusion": "success",
                            "completed_at": "2026-12-16T12:00:00Z",
                        }
                    ]
                },
                {},
            ),
            f"/repos/acme/app/commits/{'f' * 40}/status": Response(
                200, {"statuses": []}, {}
            ),
            f"/repos/acme/app/commits/{'f' * 40}/check-runs?per_page=100": Response(
                200, {"check_runs": []}, {}
            ),
        }
    )

    monkeypatch.setattr(paperclip_mod, "PaperclipClient", FakePaperclip)
    monkeypatch.setattr(
        "control_plane.git_provider.create_provider",
        lambda kind, origin, token, **opts: GitHubProvider(client=gh_client),  # type: ignore[arg-type]
    )

    readers = collect.live_readers(
        collect.LiveSettings(
            "http://127.0.0.1:3100",
            "pc-tok",
            "co-1",
            "acme/app",
            GITHUB_DEFAULT_ORIGIN,
            "gh-tok",
            git_provider="github",
        )
    )
    bundles = collect.collect_bundles(readers)
    assert len(bundles) == 1
    assert bundles[0]["statuses"]["head"] == [
        {
            "context": "campo/check",
            "state": "success",
            "at": "2026-12-16T12:00:00Z",
        }
    ]
