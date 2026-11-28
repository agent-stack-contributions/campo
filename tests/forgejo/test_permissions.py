"""Execute native least-privilege and trust-path controls before production admission."""

from .test_delivery import ROUTE, approve, change, execute, merge, set_status
from .tokens import scope_delivery_tokens


def test_read_only_merger_is_rejected_by_native_push_hook(forge):
    forge.policy()
    _, teams = forge.api("owner", "GET", "/orgs/sample-studio/teams")
    team = next(t for t in teams if t["name"] == "example-project-mergers")
    assert (
        forge.api(
            "owner",
            "PATCH",
            f"/teams/{team['id']}",
            {
                "units": ["repo.code", "repo.pulls"],
                "units_map": {"repo.code": "read", "repo.pulls": "write"},
                "permission": "read",
            },
        )[0]
        == 200
    )
    assert forge.api("author", "POST", ROUTE + "/forks", {"name": "proposal"})[0] == 202
    scope_delivery_tokens(forge)
    head = change(forge, "VALUE = 42\n")
    _, pull = forge.api(
        "author",
        "POST",
        ROUTE + "/pulls",
        {
            "title": "Read-only-source merger qualification",
            "head": "fixture-author:main",
            "base": "main",
        },
    )
    execute(forge, head, expected=True)
    set_status(forge, head, "success", actor="owner")
    assert (
        forge.api(
            "merger",
            "POST",
            ROUTE + "/statuses/" + head,
            {"state": "success", "context": "forged/status"},
        )[0]
        == 403
    )
    approve(forge, "reviewer", pull["number"], head)
    approve(forge, "verifier", pull["number"], head)
    status, body = merge(forge, pull["number"], head)
    assert status == 409, body
    assert "not allowed to push" in body["message"]
    _, main = forge.api("owner", "GET", ROUTE + "/branches/main")
    assert main["commit"]["id"] != head
    assert not forge.api("owner", "GET", ROUTE + f"/pulls/{pull['number']}")[1][
        "merged"
    ]
    forge.events.append(
        {
            "case": "source-read-only-merger-refused",
            "head": head,
            "status_forgery_status": 403,
            "native_merge_status": status,
        }
    )


def test_trust_files_stay_blocked_for_every_service_identity(forge):
    forge.policy({"protected_paths": [".forgejo/**", "policy/**"]})
    assert forge.api("author", "POST", ROUTE + "/forks", {"name": "proposal"})[0] == 202
    scope_delivery_tokens(forge)
    head = change(
        forge,
        "# Synthetic control-plane change\n",
        name=".forgejo/workflows/change.yaml",
    )
    _, pull = forge.api(
        "author",
        "POST",
        ROUTE + "/pulls",
        {
            "title": "Synthetic protected trust-path change",
            "head": "fixture-author:main",
            "base": "main",
        },
    )
    set_status(forge, head, "success", actor="owner")
    approve(forge, "reviewer", pull["number"], head)
    approve(forge, "verifier", pull["number"], head)
    status, body = merge(forge, pull["number"], head)
    assert status == 405
    assert "Changed protected files" in body["message"]
    for actor in ("author", "reviewer", "verifier", "merger"):
        status, body = forge.api(
            actor,
            "POST",
            ROUTE + f"/pulls/{pull['number']}/merge",
            {"Do": "fast-forward-only", "head_commit_id": head, "force_merge": True},
        )
        assert status in {403, 405}
        assert not forge.api("owner", "GET", ROUTE + f"/pulls/{pull['number']}")[1][
            "merged"
        ]
        forge.events.append(
            {
                "case": "service-cannot-force-trust-path-merge",
                "actor": actor,
                "status": status,
                "body": body,
            }
        )
