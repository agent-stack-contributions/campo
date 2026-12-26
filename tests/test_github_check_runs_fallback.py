"""Tests for fine-grained PAT fallback when GitHub `/check-runs` returns HTTP 403."""

from __future__ import annotations

import pytest

from control_plane.clients.http import ClientError, PageCapExceeded, Response
from control_plane.git_provider.github import GitHubProvider

SHA = "a" * 40


class _FakeClient:
    origin = "https://api.github.com"

    def __init__(self, routes: dict[str, Response]) -> None:
        self._routes = routes

    def request(self, method: str, path: str) -> Response:
        assert method == "GET"
        if path not in self._routes:
            raise AssertionError(f"unexpected request path: {path}")
        return self._routes[path]

    def call(self, path: str) -> object:
        response = self.request("GET", path)
        if response.status != 200:
            raise ClientError("GET", path, response.status)
        return response.data


def _pat_403(permission: str) -> Response:
    return Response(
        403,
        {"message": "Resource not accessible by personal access token"},
        {"x-accepted-github-permissions": permission},
    )


def test_check_runs_pat_403_falls_back_to_workflow_runs() -> None:
    provider = GitHubProvider(
        client=_FakeClient(  # type: ignore[arg-type]
            {
                f"/repos/simienlabs/app/commits/{SHA}/status": Response(
                    200,
                    {
                        "statuses": [
                            {
                                "context": "legacy/lint",
                                "state": "success",
                                "created_at": "2026-12-25T10:00:00Z",
                            }
                        ]
                    },
                    {},
                ),
                f"/repos/simienlabs/app/commits/{SHA}/check-runs?per_page=100": (
                    _pat_403("checks=read")
                ),
                f"/repos/simienlabs/app/actions/runs?head_sha={SHA}&per_page=100": (
                    Response(
                        200,
                        {
                            "workflow_runs": [
                                {
                                    "name": "CI",
                                    "status": "completed",
                                    "conclusion": "success",
                                    "updated_at": "2026-12-25T10:02:00Z",
                                },
                                {
                                    "name": "Deploy",
                                    "status": "completed",
                                    "conclusion": "failure",
                                    "updated_at": "2026-12-25T10:03:00Z",
                                },
                                {
                                    "name": "Docs",
                                    "status": "completed",
                                    "conclusion": "skipped",
                                    "updated_at": "2026-12-25T10:04:00Z",
                                },
                                {
                                    "name": "E2E",
                                    "status": "in_progress",
                                    "conclusion": None,
                                    "run_started_at": "2026-12-25T10:05:00Z",
                                },
                            ]
                        },
                        {},
                    )
                ),
            }
        )
    )

    statuses = provider.list_statuses("simienlabs", "app", SHA)
    assert [(row["context"], row["status"]) for row in statuses] == [
        ("legacy/lint", "success"),
        ("CI", "success"),
        ("Deploy", "failure"),
        ("Docs", "success"),
        ("E2E", "pending"),
    ]
    assert all(row["commit_id"] == SHA for row in statuses)


def test_both_check_and_actions_403_fail_closed_even_with_passing_legacy_status() -> (
    None
):
    provider = GitHubProvider(
        client=_FakeClient(  # type: ignore[arg-type]
            {
                f"/repos/simienlabs/app/commits/{SHA}/status": Response(
                    200,
                    {"statuses": [{"context": "legacy/ci", "state": "success"}]},
                    {},
                ),
                f"/repos/simienlabs/app/commits/{SHA}/check-runs?per_page=100": (
                    _pat_403("checks=read")
                ),
                f"/repos/simienlabs/app/actions/runs?head_sha={SHA}&per_page=100": (
                    _pat_403("actions=read")
                ),
            }
        )
    )

    with pytest.raises(ClientError):
        provider.list_statuses("simienlabs", "app", SHA)


@pytest.mark.parametrize(
    "response",
    [
        Response(
            403,
            {"message": "API rate limit exceeded"},
            {"x-ratelimit-remaining": "0"},
        ),
        Response(
            403,
            {"message": "Resource not accessible by personal access token"},
            {"retry-after": "60", "x-accepted-github-permissions": "checks=read"},
        ),
        Response(
            403,
            {"message": "Secondary rate limit exceeded"},
            {"x-accepted-github-permissions": "checks=read"},
        ),
        Response(
            403,
            {
                "message": "Resource protected by organization SAML enforcement. "
                "You must grant your Personal Access token access to this organization."
            },
            {"x-accepted-github-permissions": "checks=read"},
        ),
        Response(
            403,
            {
                "message": "Although you appear to have the correct authorization "
                "credentials, the organization has an IP allow list enabled."
            },
            {"x-accepted-github-permissions": "checks=read"},
        ),
        Response(
            403,
            {
                "message": "Although you appear to have the correct authorization "
                "credentials, the organization has enabled OAuth App access restrictions."
            },
            {"x-accepted-github-permissions": "checks=read"},
        ),
        Response(401, {"message": "Bad credentials"}, {}),
        Response(500, {"message": "Internal error"}, {}),
    ],
)
def test_check_runs_non_permission_errors_still_raise(response: Response) -> None:
    provider = GitHubProvider(
        client=_FakeClient(  # type: ignore[arg-type]
            {
                f"/repos/simienlabs/app/commits/{SHA}/status": Response(
                    200, {"statuses": []}, {}
                ),
                f"/repos/simienlabs/app/commits/{SHA}/check-runs?per_page=100": (
                    response
                ),
            }
        )
    )

    with pytest.raises(ClientError):
        provider.list_statuses("simienlabs", "app", SHA)


def test_workflow_runs_follows_link_pagination() -> None:
    page1 = f"/repos/simienlabs/app/actions/runs?head_sha={SHA}&per_page=100"
    page2 = f"/repos/simienlabs/app/actions/runs?head_sha={SHA}&per_page=100&page=2"
    provider = GitHubProvider(
        client=_FakeClient(  # type: ignore[arg-type]
            {
                f"/repos/simienlabs/app/commits/{SHA}/status": Response(
                    200, {"statuses": []}, {}
                ),
                f"/repos/simienlabs/app/commits/{SHA}/check-runs?per_page=100": (
                    _pat_403("checks=read")
                ),
                page1: Response(
                    200,
                    {
                        "workflow_runs": [
                            {
                                "name": "CI",
                                "status": "completed",
                                "conclusion": "success",
                            }
                        ]
                    },
                    {"link": f'<https://api.github.com{page2}>; rel="next"'},
                ),
                page2: Response(
                    200,
                    {
                        "workflow_runs": [
                            {
                                "name": "Lint",
                                "status": "completed",
                                "conclusion": "success",
                            }
                        ]
                    },
                    {},
                ),
            }
        )
    )

    statuses = provider.list_statuses("simienlabs", "app", SHA)
    assert [(row["context"], row["status"]) for row in statuses] == [
        ("CI", "success"),
        ("Lint", "success"),
    ]


def test_workflow_runs_enforces_page_cap() -> None:
    page1 = f"/repos/simienlabs/app/actions/runs?head_sha={SHA}&per_page=100"
    page2 = f"/repos/simienlabs/app/actions/runs?head_sha={SHA}&per_page=100&page=2"
    provider = GitHubProvider(
        max_pages=1,
        client=_FakeClient(  # type: ignore[arg-type]
            {
                f"/repos/simienlabs/app/commits/{SHA}/status": Response(
                    200, {"statuses": []}, {}
                ),
                f"/repos/simienlabs/app/commits/{SHA}/check-runs?per_page=100": (
                    _pat_403("checks=read")
                ),
                page1: Response(
                    200,
                    {"workflow_runs": []},
                    {"link": f'<https://api.github.com{page2}>; rel="next"'},
                ),
            }
        ),
    )

    with pytest.raises(PageCapExceeded):
        provider.list_statuses("simienlabs", "app", SHA)


@pytest.mark.parametrize(
    "response",
    [
        Response(502, {"message": "Bad gateway"}, {}),
        Response(200, ["not-a-dict"], {}),
        Response(200, {"workflow_runs": "not-a-list"}, {}),
    ],
)
def test_workflow_runs_rejects_5xx_and_malformed_responses(
    response: Response,
) -> None:
    provider = GitHubProvider(
        client=_FakeClient(  # type: ignore[arg-type]
            {
                f"/repos/simienlabs/app/commits/{SHA}/status": Response(
                    200, {"statuses": []}, {}
                ),
                f"/repos/simienlabs/app/commits/{SHA}/check-runs?per_page=100": (
                    _pat_403("checks=read")
                ),
                f"/repos/simienlabs/app/actions/runs?head_sha={SHA}&per_page=100": (
                    response
                ),
            }
        )
    )

    with pytest.raises(ClientError):
        provider.list_statuses("simienlabs", "app", SHA)


def test_actions_rate_limit_403_still_raises() -> None:
    provider = GitHubProvider(
        client=_FakeClient(  # type: ignore[arg-type]
            {
                f"/repos/simienlabs/app/commits/{SHA}/status": Response(
                    200, {"statuses": []}, {}
                ),
                f"/repos/simienlabs/app/commits/{SHA}/check-runs?per_page=100": (
                    _pat_403("checks=read")
                ),
                f"/repos/simienlabs/app/actions/runs?head_sha={SHA}&per_page=100": (
                    Response(
                        403,
                        {"message": "API rate limit exceeded"},
                        {"x-ratelimit-remaining": "0"},
                    )
                ),
            }
        )
    )

    with pytest.raises(ClientError):
        provider.list_statuses("simienlabs", "app", SHA)
