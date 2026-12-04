"""Read back the guest's Forgejo import policy before releasing an import."""

from unittest.mock import Mock, call

import pytest

from campo_app.sandbox import forge, services
from campo_app.sandbox.handoff import BASE_REF

BASE = "a" * 40


@pytest.fixture
def repo():
    api = services.Api("http://127.0.0.1:3000")
    api.authenticate("owner", "fixture")
    return forge.Repository(api, "example", "fixture")


def owned(repo, **overrides):
    return {
        "description": repo.marker,
        "full_name": f"owner/{repo.alias}",
        "default_branch": "main",
        "private": True,
        "mirror": False,
        "fork": False,
        "has_actions": False,
        **overrides,
    }


def test_prepare_creates_private_repository_and_disables_actions(repo, monkeypatch):
    api_calls = Mock(
        side_effect=[
            services.ApiError(repo.route, 404),
            None,
            owned(repo, has_actions=True),
            None,
            owned(repo),
        ]
    )
    monkeypatch.setattr(repo.api, "call", api_calls)
    repo.prepare()
    assert api_calls.call_args_list == [
        call(repo.route),
        call(
            "/api/v1/user/repos",
            {
                "name": "example",
                "description": repo.marker,
                "default_branch": "main",
                "private": True,
                "auto_init": False,
            },
        ),
        call(repo.route),
        call(repo.route, {"has_actions": False}, method="PATCH"),
        call(repo.route),
    ]


@pytest.mark.parametrize("retry", [False, True])
def test_add_protects_and_checks_the_imported_ref(repo, tmp_path, monkeypatch, retry):
    bundle = tmp_path / "example.bundle"
    ref = f"{BASE}\t{BASE_REF}"
    steps = Mock()
    steps.git.side_effect = [
        "",  # init
        "",  # bundle verify
        f"{BASE} {BASE_REF}",
        "",  # fetch
        ref if retry else "",
        *([] if retry else [""]),  # first push
        ref,
    ]
    monkeypatch.setattr(forge, "git", steps.git)
    monkeypatch.setattr(forge.Repository, "prepare", steps.prepare)
    monkeypatch.setattr(forge.Repository, "require_actions_disabled", steps.actions)
    monkeypatch.setattr(forge.Repository, "protect", steps.protect)
    steps.owned.side_effect = [owned(repo, empty=True), owned(repo, empty=False)]
    monkeypatch.setattr(forge.Repository, "require_owned", steps.owned)
    monkeypatch.setattr("campo_app.sandbox.services.time.sleep", steps.sleep)

    forge.add(repo, tmp_path, BASE, bundle)

    remote = {"headers": repo.headers}
    assert steps.mock_calls[4:] == [
        call.prepare(),
        call.git(tmp_path, "ls-remote", "--refs", "--", repo.origin, **remote),
        *(
            []
            if retry
            else [
                call.git(
                    tmp_path,
                    "push",
                    "--",
                    repo.origin,
                    f"{BASE_REF}:{BASE_REF}",
                    **remote,
                )
            ]
        ),
        call.actions(),
        call.protect(create=True),
        call.git(
            tmp_path, "ls-remote", "--refs", "--", repo.origin, BASE_REF, **remote
        ),
        call.owned(),
        call.sleep(2),
        call.owned(),
    ]


def test_protection_creation_reads_back_the_result(repo, monkeypatch):
    endpoint = repo.route + "/branch_protections"
    policy = {"rule_name": "main", **forge.PROTECTION}
    api_calls = Mock(
        side_effect=[services.ApiError(endpoint + "/main", 404), {}, policy]
    )
    monkeypatch.setattr(repo.api, "call", api_calls)
    repo.protect(create=True)
    assert api_calls.call_args_list == [
        call(endpoint + "/main"),
        call(endpoint, policy),
        call(endpoint + "/main"),
    ]


@pytest.mark.parametrize(
    ("response", "error", "message"),
    [
        (None, RuntimeError, "did not return a JSON object"),
        ({}, ValueError, "does not belong"),
    ],
)
def test_import_rejects_unidentified_repository(
    repo, monkeypatch, response, error, message
):
    monkeypatch.setattr(repo.api, "call", Mock(return_value=response))
    with pytest.raises(error, match=message):
        repo.require_owned()


def test_tampered_protection_is_refused(repo, monkeypatch):
    monkeypatch.setattr(
        repo.api,
        "call",
        Mock(
            return_value={**forge.PROTECTION, "rule_name": "main", "enable_push": True}
        ),
    )
    with pytest.raises(RuntimeError, match="protection does not match"):
        repo.protect()


def test_actions_must_stay_disabled(repo, monkeypatch):
    monkeypatch.setattr(
        repo.api, "call", Mock(return_value=owned(repo, has_actions=True))
    )
    with pytest.raises(RuntimeError, match="Actions are still enabled"):
        repo.require_actions_disabled()
