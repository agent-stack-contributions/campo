"""Native scoped-token issuance in fixture operator memory; never candidate execution."""

import base64
import json
import urllib.error
import urllib.request


def account_request(forge, actor, method, path, body=None):
    basic = base64.b64encode(
        ("fixture-" + actor + ":" + forge.passwords[actor]).encode()
    ).decode()
    request = urllib.request.Request(  # noqa: S310 -- disposable loopback instance only
        forge.origin + "/api/v1" + path,
        method=method,
        headers={"Authorization": "Basic " + basic, "Content-Type": "application/json"},
        data=json.dumps(body).encode() if body is not None else None,
    )
    try:
        with urllib.request.urlopen(request, timeout=15) as response:  # noqa: S310 -- fixture operator boundary
            data = response.read()
            return response.status, json.loads(data) if data else None
    except urllib.error.HTTPError as error:
        message = json.loads(error.read()).get(
            "message", "Native token request rejected"
        )
        forge.events.append(
            {
                "case": "native-token-api-refusal",
                "status": error.code,
                "message": message,
            }
        )
        raise RuntimeError(message) from None


def scope_delivery_tokens(forge):
    """Replace broad bootstrap tokens with native repository-scoped role tokens."""
    # Broader account ACLs must not make a repository-scoped token broader.
    for actor in ("author", "reviewer", "verifier", "merger"):
        assert (
            forge.api(
                "owner",
                "PUT",
                "/repos/sample-studio/unrelated-project/collaborators/fixture-" + actor,
                {"permission": "write"},
            )[0]
            == 204
        )
        assert (
            account_request(
                forge, actor, "GET", "/repos/sample-studio/unrelated-project"
            )[0]
            == 200
        )
        route = "/users/fixture-" + actor + "/tokens"
        _, old_tokens = account_request(forge, actor, "GET", route)
        repositories = [{"owner": "sample-studio", "name": "example-project"}]
        if actor == "author":
            repositories.append({"owner": "fixture-author", "name": "proposal"})
        scopes = ["write:repository"]
        status, issued = account_request(
            forge,
            actor,
            "POST",
            route,
            {"name": "native-delivery", "scopes": scopes, "repositories": repositories},
        )
        assert status == 201
        for token in old_tokens:
            assert (
                account_request(forge, actor, "DELETE", route + "/" + str(token["id"]))[
                    0
                ]
                == 204
            )
        assert forge.api(actor, "GET", "/repos/sample-studio/example-project")[0] == 401
        forge.tokens[actor] = issued["sha1"]
        assert forge.api(actor, "GET", "/repos/sample-studio/example-project")[0] == 200
        unrelated = "/repos/sample-studio/unrelated-project"
        # Pinned native limitation: metadata remains visible via the account's
        # unrelated ACL, but source and mutation permissions are removed.
        status, metadata = forge.api(actor, "GET", unrelated)
        assert status == 200
        assert not any(metadata["permissions"].values())
        assert account_request(forge, actor, "GET", unrelated + "/contents")[0] == 200
        assert forge.api(actor, "GET", unrelated + "/contents")[0] == 403
        assert (
            forge.api(
                actor,
                "POST",
                unrelated + "/branches",
                {
                    "new_branch_name": "forbidden",
                    "old_branch_name": "main",
                },
            )[0]
            == 403
        )
        foreign_git = forge.git(
            actor,
            "ls-remote",
            forge.origin + "/sample-studio/unrelated-project.git",
            allow_failure=True,
        )
        assert foreign_git.returncode != 0
        forge.events.append(
            {
                "case": "native-minimum-role-token",
                "actor": actor,
                "scopes": scopes,
                "repositories": repositories,
                "bootstrap_token_revoked_status": 401,
                "unrelated_account_access": 200,
                "unrelated_metadata_access": 200,
                "unrelated_source_read": 403,
                "unrelated_branch_write": 403,
                "unrelated_git_exit": foreign_git.returncode,
                "unrelated_git_stderr": foreign_git.stderr,
            }
        )
