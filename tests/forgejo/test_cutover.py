"""Qualify native client and automatic merge behavior needed by live cutovers."""

import time

import pytest

from .test_delivery import ROUTE, approve, change, merge, set_status
from .tokens import account_request, scope_delivery_tokens


def test_repository_limited_token_cannot_use_account_identity_endpoint(forge):
    forge.policy()
    assert forge.api("author", "POST", ROUTE + "/forks", {"name": "proposal"})[0] == 202
    scope_delivery_tokens(forge)
    status, result = forge.api("author", "GET", "/user")
    assert status == 403
    assert forge.api("author", "GET", "/repos/fixture-author/proposal")[1][
        "permissions"
    ]["push"]
    assert not forge.api("author", "GET", ROUTE)[1]["permissions"]["push"]
    forge.events.append(
        {
            "case": "scoped-author-account-endpoint-refused",
            "status": status,
            "body": result,
        }
    )


def test_repeated_native_auto_merge_request_is_observable(forge):
    forge.policy()
    assert forge.api("author", "POST", ROUTE + "/forks", {"name": "proposal"})[0] == 202
    scope_delivery_tokens(forge)
    head = change(forge, "VALUE = 42\n")
    status, pull = forge.api(
        "author",
        "POST",
        ROUTE + "/pulls",
        {
            "title": "Native queue repetition",
            "head": "fixture-author:main",
            "base": "main",
        },
    )
    assert status == 201
    set_status(forge, head, "pending")
    first = merge(forge, pull["number"], head, queued=True)
    assert first[0] == 201
    second = merge(forge, pull["number"], head, queued=True)
    assert second[0] in {201, 409}
    _, native_pull = forge.api("owner", "GET", ROUTE + f"/pulls/{pull['number']}")
    forge.events.append(
        {
            "case": "native-repeat-auto-merge",
            "first": first,
            "second": second,
            "pull": native_pull,
        }
    )
    assert not native_pull["merged"]
    approve(forge, "reviewer", pull["number"], head)
    approve(forge, "verifier", pull["number"], head)
    set_status(forge, head, "success")
    for _ in range(60):
        _, current = forge.api("owner", "GET", ROUTE + f"/pulls/{pull['number']}")
        if current["merged"]:
            break
        time.sleep(1)
    assert current["merged"]
    assert current["merged_by"]["login"] == "fixture-merger"
    assert (
        forge.api("owner", "GET", ROUTE + "/branches/main")[1]["commit"]["id"] == head
    )


def test_undeclared_repository_administrator_blocks_admission(forge):
    forge.policy()
    assert (
        forge.api(
            "owner",
            "PUT",
            ROUTE + "/collaborators/fixture-outsider",
            {"permission": "admin"},
        )[0]
        == 204
    )
    with pytest.raises(AssertionError):
        forge.policy()


def test_native_operator_issues_and_revokes_a_selected_repository_token(forge):
    forge.policy()
    assert forge.api("author", "POST", ROUTE + "/forks", {"name": "proposal"})[0] == 202
    status, identity = account_request(
        forge, "owner", "GET", "/user?sudo=fixture-author"
    )
    assert status == 200
    assert identity["login"] == "fixture-author"
    with pytest.raises(RuntimeError):
        account_request(forge, "author", "GET", "/user?sudo=fixture-reviewer")
    route = "/users/fixture-author/tokens"
    status, issued = account_request(
        forge,
        "owner",
        "POST",
        route + "?sudo=fixture-author",
        {
            "name": "owner-provisioned",
            "scopes": ["write:repository"],
            "repositories": [
                {"owner": "sample-studio", "name": "example-project"},
                {"owner": "fixture-author", "name": "proposal"},
            ],
        },
    )
    assert status == 201
    old = forge.tokens["author"]
    forge.tokens["author"] = issued["sha1"]
    assert forge.api("author", "GET", "/user")[0] == 403
    assert not forge.api("author", "GET", ROUTE)[1]["permissions"]["push"]
    assert forge.api("author", "GET", "/repos/fixture-author/proposal")[1][
        "permissions"
    ]["push"]
    assert (
        forge.api("author", "GET", "/repos/sample-studio/unrelated-project/contents")[0]
        == 404
    )
    assert (
        account_request(
            forge,
            "owner",
            "DELETE",
            route + "/" + str(issued["id"]) + "?sudo=fixture-author",
        )[0]
        == 204
    )
    assert forge.api("author", "GET", ROUTE)[0] == 401
    forge.tokens["author"] = old
    forge.events.append(
        {
            "case": "native-owner-provisioning",
            "owner_impersonates_target": True,
            "non_admin_impersonation_denied": True,
            "selected_repositories": 2,
            "canonical_push": False,
            "fork_push": True,
            "revoked_token_status": 401,
            "account_password_changed": False,
        }
    )
