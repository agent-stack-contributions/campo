"""Read back the guest's Forgejo import policy before releasing an import."""

from unittest.mock import Mock, call

import pytest

from control_plane.clients.http import Response
from control_plane.sandbox import forge, forge_repo, services
from control_plane.sandbox.handoff import BASE_REF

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
            [],  # opting out lists the repository's runner registrations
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
        call(repo.route + "/actions/runners"),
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
    monkeypatch.setattr("control_plane.sandbox.services.time.sleep", steps.sleep)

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


@pytest.fixture
def opted(repo):
    return forge.Repository(repo.api, "example", "fixture", actions=True)


GATE = {
    **forge.PROTECTION,
    "rule_name": "main",
    "required_approvals": 2,
    "enable_status_check": True,
    "status_check_contexts": ["campo/check"],
    "protected_file_patterns": ".forgejo/**;mise.toml",
}


def test_an_opted_in_prepare_turns_actions_on(opted, monkeypatch):
    api_calls = Mock(
        side_effect=[
            owned(opted, has_actions=False),
            None,
            owned(opted, has_actions=True),
            [],  # runners
        ]
    )
    monkeypatch.setattr(opted.api, "call", api_calls)
    opted.prepare()
    assert call(opted.route, {"has_actions": True}, method="PATCH") in (
        api_calls.call_args_list
    )


def test_an_opted_in_repository_with_actions_off_is_refused(opted, monkeypatch):
    monkeypatch.setattr(opted.api, "call", Mock(return_value=owned(opted)))
    with pytest.raises(RuntimeError, match="not enabled for opted-in"):
        opted.require_actions_policy()


def test_a_default_repository_with_actions_on_is_refused(repo, monkeypatch):
    monkeypatch.setattr(
        repo.api, "call", Mock(return_value=owned(repo, has_actions=True))
    )
    with pytest.raises(RuntimeError, match="Actions are still enabled"):
        repo.require_actions_policy()


def refused(repository, operation, tmp_path):
    if operation == "sync":
        forge.sync(repository, tmp_path, BASE, (BASE, None), tmp_path)
    else:
        forge.export(repository, tmp_path, BASE, ("x", BASE), tmp_path)


@pytest.mark.parametrize("operation", ["sync", "export"])
@pytest.mark.parametrize("case", [(True, False), (False, True)])
def test_sync_and_export_refuse_divergence_in_either_direction(
    repo, tmp_path, monkeypatch, operation, case
):
    opted_in, saved = case
    repository = forge.Repository(repo.api, "example", "fixture", actions=opted_in)
    monkeypatch.setattr(
        repo.api, "call", Mock(return_value=owned(repo, has_actions=saved))
    )
    with pytest.raises(RuntimeError, match="Actions"):
        refused(repository, operation, tmp_path)


def test_an_opted_in_sync_keeps_actions_on(opted, monkeypatch):
    monkeypatch.setattr(
        opted.api,
        "call",
        Mock(
            side_effect=[
                owned(opted, has_actions=True),
                [{"id": 1, "labels": ["campo-offline"]}],
            ]
        ),
    )
    opted.require_actions_policy()
    assert call(opted.route, {"has_actions": False}, method="PATCH") not in (
        opted.api.call.call_args_list
    )


def test_a_runner_without_a_campo_label_is_refused(opted, monkeypatch):
    runner = {"id": 1, "name": "x", "labels": ["ubuntu-24.04"]}
    monkeypatch.setattr(
        opted.api,
        "call",
        Mock(side_effect=[owned(opted, has_actions=True), [runner]]),
    )
    with pytest.raises(RuntimeError, match="without a Campo label"):
        opted.require_actions_policy()


def test_opting_out_deletes_the_runners(repo, monkeypatch):
    api_calls = Mock(side_effect=[[{"id": 7}], None])
    monkeypatch.setattr(repo.api, "call", api_calls)
    repo.delete_runners()
    assert api_calls.call_args_list[1] == call(
        repo.route + "/actions/runners/7", method="DELETE"
    )


def test_an_already_disabled_runner_route_is_not_an_error(repo, monkeypatch):
    monkeypatch.setattr(
        repo.api, "call", Mock(side_effect=services.ApiError(repo.route, 404))
    )
    repo.delete_runners()


def test_a_runner_with_dict_labels_is_still_read(opted, monkeypatch):
    runner = {"id": 1, "name": "x", "labels": [{"name": "campo-offline"}]}
    monkeypatch.setattr(
        opted.api,
        "call",
        Mock(side_effect=[owned(opted, has_actions=True), [runner]]),
    )
    opted.require_actions_policy()


def test_opting_out_retries_a_failed_runner_delete(repo, monkeypatch):
    delete = repo.route + "/actions/runners/7"
    api_calls = Mock(
        side_effect=[
            # First prepare: the delete fails, so has_actions stays on.
            owned(repo, has_actions=True),
            [{"id": 7, "labels": ["campo"]}],
            services.ApiError(delete, 500),
            # Second prepare: the delete succeeds before has_actions is off.
            owned(repo, has_actions=True),
            [{"id": 7, "labels": ["campo"]}],
            None,
            None,
            owned(repo),
        ]
    )
    monkeypatch.setattr(repo.api, "call", api_calls)

    with pytest.raises(services.ApiError):
        repo.prepare()

    repo.prepare()

    assert api_calls.call_args_list == [
        call(repo.route),
        call(repo.route + "/actions/runners"),
        call(delete, method="DELETE"),
        call(repo.route),
        call(repo.route + "/actions/runners"),
        call(delete, method="DELETE"),
        call(repo.route, {"has_actions": False}, method="PATCH"),
        call(repo.route),
    ]


def test_a_gate_read_back_passes_for_an_opted_in_repository(opted, monkeypatch):
    monkeypatch.setattr(opted.api, "call", Mock(return_value=GATE))
    opted.protect()


def test_the_baseline_still_passes_for_an_opted_in_repository(opted, monkeypatch):
    monkeypatch.setattr(
        opted.api, "call", Mock(return_value={**forge.PROTECTION, "rule_name": "main"})
    )
    opted.protect()


@pytest.mark.parametrize(
    "weaker",
    [
        {"required_approvals": 0},
        {"enable_push": True},
        {"status_check_contexts": ["other"]},
        {"protected_file_patterns": ""},
    ],
)
def test_an_opted_in_gate_can_not_be_weaker(opted, monkeypatch, weaker):
    monkeypatch.setattr(opted.api, "call", Mock(return_value=GATE | weaker))
    with pytest.raises(RuntimeError, match="protection does not match"):
        opted.protect()


def test_a_default_repository_still_requires_the_baseline_exactly(repo, monkeypatch):
    monkeypatch.setattr(repo.api, "call", Mock(return_value=GATE))
    with pytest.raises(RuntimeError, match="protection does not match"):
        repo.protect()


def status(number, state, context="campo/check", **extra):
    return {"id": number, "context": context, "status": state, **extra}


@pytest.mark.parametrize(
    ("rows", "state"),
    [
        ([status(1, "success")], "success"),
        ([], "pending"),
        ([status(1, "success", context="other")], "pending"),
        # A later run replaces an earlier success.
        ([status(1, "success"), status(2, "failure")], "failure"),
        ([status(2, "success"), status(1, "failure")], "success"),
        # A later pending run replaces an earlier success.
        ([status(1, "success"), status(2, "pending")], "pending"),
    ],
)
def test_only_the_latest_status_on_the_exact_commit_counts(
    opted, monkeypatch, rows, state
):
    pages = Mock(return_value=rows)
    monkeypatch.setattr(forge.Repository, "pages", pages)
    assert opted.check_state(BASE) == state
    assert pages.call_args.args == (f"/commits/{BASE}/statuses",)


def advance_with(repository, monkeypatch, tmp_path, check):
    pull = {"number": 3, "head": {"sha": BASE}}
    checks = Mock(return_value=check)
    monkeypatch.setattr(forge, "proposal", Mock(return_value=pull))
    monkeypatch.setattr(forge, "approval", Mock(return_value="approved"))
    monkeypatch.setattr(forge.Repository, "check_state", checks)
    monkeypatch.setattr(forge, "current_main", Mock(return_value=BASE))
    merge = Mock()
    monkeypatch.setattr(repository.api, "call", merge)
    result = forge.advance(repository, tmp_path, "c" * 40, BASE, None)
    return result, merge


@pytest.mark.parametrize("check", ["pending", "failure", "error"])
def test_an_approval_without_a_passing_check_does_not_merge(
    opted, monkeypatch, tmp_path, check
):
    result, merge = advance_with(opted, monkeypatch, tmp_path, check)
    assert result["merged"] is False
    assert result["review"] == "check_" + check
    merge.assert_not_called()


def test_an_approval_with_a_passing_check_merges_the_exact_head(
    opted, monkeypatch, tmp_path
):
    result, merge = advance_with(opted, monkeypatch, tmp_path, "success")
    assert result["merged"] is True
    merge.assert_called_once_with(
        f"{opted.route}/pulls/3/merge",
        {"Do": "fast-forward-only", "head_commit_id": BASE},
    )


def test_an_unconfigured_repository_never_reads_check_statuses(
    repo, monkeypatch, tmp_path
):
    result, _merge = advance_with(repo, monkeypatch, tmp_path, "failure")
    assert result["merged"] is True
    assert "check" not in result


def test_admission_reads_the_opt_in_from_the_saved_policy(monkeypatch, tmp_path):
    from control_plane.sandbox import actions

    monkeypatch.setattr(forge, "PRIVATE", tmp_path)
    api = services.Api("http://127.0.0.1:3000")
    assert forge.admission(api, "example", "op", importing=False).actions is False
    actions.save(tmp_path, {"repositories": ["example"]})
    assert forge.admission(api, "example", "op", importing=False).actions is True
    assert forge.admission(api, "other", "op", importing=False).actions is False


def test_approval_survives_hidden_draft_and_open_request(repo, monkeypatch):
    # Repository.pages builds a plain JsonClient and calls paginate with
    # the full /api/v1-prefixed route. X-Total-Count 3 includes a hidden
    # PENDING draft (no row), a published approval, and an open
    # REQUEST_REVIEW request; approval() must still read the timeline.
    head = "a" * 40
    rows = [
        {
            "id": 1,
            "state": "APPROVED",
            "official": True,
            "stale": False,
            "commit_id": head,
            "submitted_at": "2026-12-22T15:00:00Z",
            "user": {"login": "reviewer"},
        },
        {"id": 2, "state": "REQUEST_REVIEW"},
    ]
    events = [
        {"type": "review", "review_id": 1},
        {"type": "review_request", "review_id": 2},
    ]
    total = {"x-total-count": "3"}
    client = Mock()
    client.request.side_effect = [
        Response(200, rows, total),
        Response(200, [], total),
        Response(200, events, {"x-total-count": "2"}),
        Response(200, None, {"x-total-count": "0"}),
    ]
    monkeypatch.setattr(forge_repo, "JsonClient", lambda *args, **kwargs: client)
    assert forge.approval(repo, {"number": 11}, head) == "approved"
    assert client.request.call_args_list[-1].args == (
        "GET",
        "/api/v1/repos/owner/example/issues/11/timeline?page=2&limit=50",
    )
