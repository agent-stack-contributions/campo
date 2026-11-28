"""Native canonical branch/tag guards preserve protected merge and idempotence."""

from .native import command
from .test_delivery import ROUTE, approve, change, merge, set_status


def test_owner_only_canonical_refs_keep_the_delivery_role_out(forge):
    policy = {"guard_canonical_refs": True}
    forge.policy(policy)
    assert "changed=0" in forge.policy(policy)
    assert forge.api("author", "POST", ROUTE + "/forks", {"name": "proposal"})[0] == 202
    head = change(forge, "VALUE = 42\n")
    status, pull = forge.api(
        "author",
        "POST",
        ROUTE + "/pulls",
        {
            "title": "Synthetic guarded migration",
            "head": "fixture-author:main",
            "base": "main",
        },
    )
    assert status == 201
    checkout = forge.root / "canonical.git"
    forge.git(
        "owner",
        "clone",
        "--bare",
        forge.origin + "/sample-studio/example-project.git",
        str(checkout),
    )
    forge.git(
        "author",
        "fetch",
        forge.origin + "/fixture-author/proposal.git",
        head,
        cwd=checkout,
    )
    for actor in ["author", "reviewer", "verifier", "merger"]:
        for ref in [
            "refs/heads/probe/nested-" + actor,
            "refs/tags/probe/nested-" + actor,
        ]:
            denied = forge.git(
                actor,
                "-c",
                "core.hooksPath=/dev/null",
                "push",
                "origin",
                head + ":" + ref,
                cwd=checkout,
                allow_failure=True,
            )
            assert denied.returncode != 0, (actor, ref)
            forge.events.append(
                {
                    "case": "canonical-ref-denied",
                    "actor": actor,
                    "ref": ref,
                    "exit": denied.returncode,
                    "stderr": denied.stderr,
                }
            )
    forge.git(
        "owner",
        "push",
        "origin",
        head + ":refs/heads/owner-qualification/pr-1-" + head,
        cwd=checkout,
    )
    forge.git("owner", "push", "origin", head + ":refs/tags/owner/nested", cwd=checkout)
    main = forge.api("owner", "GET", ROUTE + "/branches/main")[1]["commit"]["id"]
    assert (
        forge.api(
            "owner",
            "POST",
            ROUTE + "/branches",
            {"new_branch_name": "api-owner", "old_ref_name": "main"},
        )[0]
        == 201
    )
    assert (
        forge.api(
            "owner",
            "POST",
            ROUTE + "/tags",
            {"tag_name": "api-owner", "target": main},
        )[0]
        == 201
    )
    for actor in ["author", "reviewer", "verifier", "merger"]:
        branch_status, branch_body = forge.api(
            actor,
            "POST",
            ROUTE + "/branches",
            {"new_branch_name": "api-probe-" + actor, "old_ref_name": "main"},
        )
        tag_status, tag_body = forge.api(
            actor,
            "POST",
            ROUTE + "/tags",
            {"tag_name": "api-probe-" + actor, "target": main},
        )
        forge.events.append(
            {
                "case": "canonical-api-ref-denied",
                "actor": actor,
                "branch_status": branch_status,
                "branch_body": branch_body,
                "tag_status": tag_status,
                "tag_body": tag_body,
            }
        )
        assert branch_status in [403, 500], (actor, branch_status, branch_body)
        if branch_status == 500:
            log = command(["docker", "logs", forge.name])
            marker = "Not allowed to push to protected branch api-probe-" + actor
            assert marker in log
            forge.events.append(
                {"case": "native-api-500-explained-by-hook", "marker": marker}
            )
        assert tag_status in [403, 422], (actor, tag_status, tag_body)
        if tag_status == 422:
            assert "protected" in tag_body["message"].lower(), tag_body
        for ref in ["refs/heads/api-probe-" + actor, "refs/tags/api-probe-" + actor]:
            assert not forge.git(
                "owner", "ls-remote", "origin", ref, cwd=checkout
            ).stdout.strip()
    denied = forge.git(
        "owner",
        "push",
        "origin",
        head + ":refs/heads/main",
        cwd=checkout,
        allow_failure=True,
    )
    assert denied.returncode != 0
    set_status(forge, head, "success")
    approve(forge, "reviewer", pull["number"], head)
    approve(forge, "verifier", pull["number"], head)
    status, body = merge(forge, pull["number"], head)
    assert status == 200, body
    assert (
        forge.api("owner", "GET", ROUTE + "/branches/main")[1]["commit"]["id"] == head
    )
