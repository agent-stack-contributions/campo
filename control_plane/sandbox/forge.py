"""Import and export commits through the sandbox Forgejo instance."""

import argparse
import json
import os
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from control_plane.sandbox import (
    actions,
    organization,
    repository_access,
    sync_join,
    sync_review,
    team,
)
from control_plane.sandbox.forge_repo import (
    PROTECTION as PROTECTION,
)
from control_plane.sandbox.forge_repo import (
    Repository as Repository,
)
from control_plane.sandbox.handoff import (
    BASE_REF,
    RESULT_REF,
    git,
    git_ancestor,
    name,
    oid,
)
from control_plane.sandbox.install import (
    OFFLINE,
    PRIVATE,
    SETUP,
    guarded_network,
    network_policy,
    require_guest,
)
from control_plane.sandbox.services import Api, ApiError, wait, wait_for_http


def local_forge(port: int) -> Api:
    require_guest()
    forge = Api(f"http://127.0.0.1:{port}")
    forge.authenticate("owner", (PRIVATE / "forgejo-password").read_text().strip())
    wait_for_http(forge, "/api/v1/user")
    return forge


def add(repository: Repository, scratch: Path, base: str, bundle: Path) -> None:
    import_bundle(scratch, base, bundle)
    repository.prepare()
    refs = git(
        scratch,
        "ls-remote",
        "--refs",
        "--",
        repository.origin,
        headers=repository.headers,
    )
    if not refs:
        git(
            scratch,
            "push",
            "--",
            repository.origin,
            f"{BASE_REF}:{BASE_REF}",
            headers=repository.headers,
        )
    elif refs != f"{base}\t{BASE_REF}":
        raise RuntimeError(
            "The sandbox repository already contains refs beyond the imported base."
        )
    repository.require_actions_policy()
    repository.protect(create=True)
    if current_main(repository, scratch) != base:
        raise RuntimeError(
            f"Forgejo main does not match the imported commit for {repository.alias}."
        )
    # Forgejo publishes the Git ref before its push queue marks the repository ready.
    wait(
        f"Forgejo to finish importing {repository.alias}",
        repository.require_owned,
        lambda saved: saved["empty"] is False,
        timeout=30,
    )


def import_bundle(scratch: Path, head: str, bundle: Path) -> None:
    git(scratch, "init", "--bare", "--initial-branch=main")
    git(scratch, "bundle", "verify", str(bundle))
    if git(scratch, "bundle", "list-heads", str(bundle)) != f"{head} {BASE_REF}":
        raise ValueError("Import bundle does not match the selected revision.")
    git(scratch, "fetch", "--no-tags", "--", str(bundle), f"{BASE_REF}:{BASE_REF}")


def current_main(repository: Repository, scratch: Path) -> str:
    actual = git(
        scratch,
        "ls-remote",
        "--refs",
        "--",
        repository.origin,
        BASE_REF,
        headers=repository.headers,
    )
    return oid(actual.partition("\t")[0])


def main_head(repository: Repository, scratch: Path) -> dict[str, str]:
    """The commit on `main` now, so the host can export exactly that one."""
    repository.require_owned()
    return {"head": current_main(repository, scratch)}


def sync(
    repository: Repository,
    scratch: Path,
    base: str,
    selection: tuple[str, str | None],
    bundle: Path,
) -> dict[str, Any]:
    """Propose an update of main, then merge it once a teammate approves."""
    head, pending = selection
    repository.require_actions_policy()
    repository.protect()
    import_bundle(scratch, head, bundle)
    main = current_main(repository, scratch)
    if not git_ancestor(scratch, base, head):
        raise ValueError("The requested revision does not contain the imported base.")
    if pending and pending != head:
        previous = sync_join.preferred(sync_join.sync_pulls(repository, pending))
        if previous is not None:
            sync_join.require_proposal(repository, scratch, previous, pending)
        if previous is None or previous["state"] != "closed" or previous["merged"]:
            raise ValueError(
                "Confirm the previous sync or close its Forgejo pull request "
                "before proposing another revision."
            )
    if main == head:
        return {"merged": True, "head": head}
    if not git_ancestor(scratch, main, head):
        return join(repository, scratch, main, head)
    branch = sync_join.branch_name(head)
    rows = sync_join.sync_pulls(repository, head)
    pull = sync_join.preferred([row for row in rows if row["head"]["ref"] == branch])
    if pull is not None and pull["state"] == "closed":
        sync_join.require_proposal(repository, scratch, pull, head)
        if pull["merged"]:
            raise RuntimeError("The merged sync revision does not match Forgejo main.")
        return {"merged": False, "closed": True, "head": head}
    return advance(repository, scratch, main, head, pull)


def join(repository: Repository, scratch: Path, main: str, head: str) -> dict[str, Any]:
    """Update a main that has diverged from the requested revision."""
    sync_join.fetch_main(repository, scratch)
    if git_ancestor(scratch, head, main):
        if sync_join.tree(scratch, main) == sync_join.tree(scratch, head):
            return {"merged": True, "head": head, "joined": True}  # merged earlier
        # Nothing is incoming: the sandbox is only ahead.
        raise ValueError(diverged(repository, scratch, head))
    if not git(scratch, "merge-base", "--all", main, head, accept=(0, 1)):
        raise ValueError(diverged(repository, scratch, head))
    report = sync_join.describe(*sync_join.lacking(scratch, main, head))
    pull = sync_join.propose(repository, scratch, main, head, report)
    if pull["state"] == "closed":
        if pull["merged"]:
            raise RuntimeError("The merged sync revision does not match Forgejo main.")
        return {"merged": False, "closed": True, "head": head}
    joined = pull["head"]["sha"]
    # The review task repeats the report, and words the change as a join.
    pull = {**pull, "join_report": report}
    result = advance(repository, scratch, main, joined, pull)
    # The host records the owner's commit: its checkout doesn't have the joining one.
    return {**result, "head": head, "report": report, "joined": True}


def advance(
    repository: Repository,
    scratch: Path,
    main: str,
    head: str,
    pull: dict[str, Any] | None,
) -> dict[str, Any]:
    """Open or find the sync pull request, ask for its review and merge it once approved."""
    pull = proposal(repository, scratch, head, pull)
    review = repository.review
    issue = (
        sync_review.request(review, repository.alias, pull, main, head)
        if review
        else None
    )
    verdict = approval(repository, pull, head)
    check = repository.check_state(head) if repository.actions else None
    if verdict == "approved" and check not in (None, "success"):
        # Approval without a passing check on this exact head waits for the check.
        verdict = "check_" + check
    if verdict == "approved":
        repository.api.call(
            f"{repository.route}/pulls/{pull['number']}/merge",
            {"Do": "fast-forward-only", "head_commit_id": head},
        )
        if current_main(repository, scratch) != head:
            raise RuntimeError(
                f"Forgejo did not fast-forward main to {head} for {repository.alias}."
            )
        if issue and review:
            sync_review.complete(review, issue, pull, head)
        return {"merged": True, "head": head, "number": pull["number"]}
    return {
        "merged": False,
        "head": head,
        "number": pull["number"],
        "owner": repository.owner,
        "review": verdict,
        **({"check": check} if check else {}),
        "task": issue["identifier"] if issue else None,
    }


def proposal(
    repository: Repository, scratch: Path, head: str, pull: dict[str, Any] | None
) -> dict[str, Any]:
    """The pull request that fast-forwards main, created on the first run."""
    if pull is None:
        branch = sync_join.branch_name(head)
        git(
            scratch,
            "push",
            "--",
            repository.origin,
            f"{BASE_REF}:refs/heads/{branch}",
            headers=repository.headers,
        )
        pull = repository.api.call(
            f"{repository.route}/pulls",
            {
                "head": branch,
                "base": "main",
                "title": f"Sync imported source to {head[:12]}",
                "body": (
                    "Fast-forward this sandbox's working repository to the owner's "
                    "checkout. Review and approve it, or request changes. The "
                    "owner's next `campo sandbox repo sync` merges it once approved."
                ),
            },
        )
    if pull["head"]["sha"] != head:
        raise RuntimeError(
            "The Forgejo pull request does not match the imported revision."
        )
    return pull


def approval(repository: Repository, pull: dict[str, Any], head: str) -> str:
    """approved, changes_requested or pending, from each reviewer's latest review."""
    reviews: list[dict[str, Any]] = repository.pages(f"/pulls/{pull['number']}/reviews")
    latest: dict[str, dict[str, Any]] = {}
    # Forgejo's API doesn't promise an order, so sort here: a reviewer's later
    # review replaces their earlier one.
    for row in sorted(
        reviews, key=lambda row: (row.get("submitted_at") or "", row.get("id", 0))
    ):
        if row.get("state") in ("APPROVED", "REQUEST_CHANGES") and not row.get(
            "dismissed"
        ):
            latest[row["user"]["login"]] = row
    states = {row["state"] for row in latest.values()}
    if "REQUEST_CHANGES" in states:
        return "changes_requested"
    # Branch protection dismisses an approval when the head moves. Only an
    # official approval of this exact commit counts.
    if any(
        row["state"] == "APPROVED"
        and row.get("official")
        and not row.get("stale")
        and row.get("commit_id") == head
        for row in latest.values()
    ):
        return "approved"
    return "pending"


def diverged(repository: Repository, scratch: Path, head: str) -> str:
    """Name the sandbox commits that the requested revision would leave out."""
    git(
        scratch,
        "fetch",
        "--no-tags",
        "--",
        repository.origin,
        f"{BASE_REF}:refs/campo/forgejo-main",
        headers=repository.headers,
    )
    commits = git(
        scratch, "log", "--format=%h %s", f"{head}..refs/campo/forgejo-main"
    ).splitlines()
    shown = "".join(f"\n  {line}" for line in commits[:10])
    more = f"\n  and {len(commits) - 10} more" if len(commits) > 10 else ""
    return (
        f"Forgejo main of {repository.alias} has {len(commits)} commit(s) that "
        f"{head[:12]} doesn't contain:{shown}{more}\n"
        "Export them with `campo sandbox repo export`, bring them into your "
        "checkout, and sync from there."
    )


def export(
    repository: Repository,
    scratch: Path,
    base: str,
    selection: tuple[str, str],
    bundle: Path,
) -> None:
    branch, expected = selection
    repository.require_actions_policy()
    repository.protect()
    git(scratch, "init", "--bare", "--initial-branch=candidate")
    selected = f"refs/heads/{branch}"
    git(scratch, "check-ref-format", selected)
    git(
        scratch,
        "fetch",
        "--no-tags",
        "--",
        repository.origin,
        f"{selected}:{RESULT_REF}",
        headers=repository.headers,
    )
    head = oid(git(scratch, "rev-parse", RESULT_REF))
    if head != expected:
        raise RuntimeError(
            f"{repository.alias}:{branch} moved. Expected {expected}, fetched {head}."
        )
    if not git_ancestor(scratch, base, head):
        raise RuntimeError(
            f"{repository.alias}:{branch} at {head} doesn't contain the imported "
            f"base {base}. Its history was rewritten."
        )
    git(scratch, "update-ref", BASE_REF, base)
    git(scratch, "bundle", "create", str(bundle), BASE_REF, RESULT_REF)


def check_result(repository: Repository, commit: str) -> dict[str, Any]:
    """The latest `campo/check` on this commit; `check` is None without a result."""
    repository.require_actions_policy()
    return {"commit": commit, "check": repository.latest_check(commit)}


def admission(
    api: Api,
    alias: str,
    operation: str,
    *,
    importing: bool,
    access: dict[str, Any] | None = None,
) -> Repository:
    directory = PRIVATE / "team"
    opted = actions.opted_in(PRIVATE, alias)
    repository = Repository(api, alias, operation, actions=opted)
    if not (directory / "hermes-profile-policy.json").is_file():
        return repository
    team.admitted_repository(directory)  # Reject ambiguous legacy policies.
    admitted = repository_access.aliases(directory)
    rules = (access or {}).get("repositories", {})
    if importing and rules and (alias in admitted or alias in rules):
        repository_access.validate_aliases(access, admitted | {alias})
        managed = json.loads((directory / team.POLICY).read_text())
        paperclip = team.paperclip_owner(directory, managed)
        repository_access.validate_subjects(
            directory, access, repository_access.roster(managed, paperclip)
        )
    if admitted and alias not in admitted and (not importing or alias not in rules):
        return repository
    if not admitted or alias not in admitted:
        # Keep a matching legacy import in its existing namespace.
        try:
            repository.require_owned()
        except ApiError as error:
            if error.status != 404:
                raise
            if not importing:
                return repository
        else:
            return repository
    if importing:
        team.organization(api)
    return Repository(
        api, alias, operation, owner=team.ORGANIZATION, review=directory, actions=opted
    )


def lock() -> None:
    require_guest()
    # The first repository import closes the guest unless it was opened on purpose.
    policy = network_policy(PRIVATE)
    guarded_network(policy=OFFLINE if policy == SETUP else policy)


def finish_board() -> None:
    from control_plane.sandbox import board, guest, install

    if (PRIVATE / board.ENABLED).is_file():
        board.reconcile(guest.inventory(), guest.tools_for(install.ROOT))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["add", "sync", "export", "check", "head"])
    parser.add_argument("port", type=int)
    parser.add_argument("alias", type=name)
    parser.add_argument("base", type=oid)
    parser.add_argument("bundle", type=Path)
    args = parser.parse_args()
    operation, *selection = json.load(sys.stdin)
    os.umask(0o077)
    forge = local_forge(args.port)
    directory = PRIVATE / "team"
    access = repository_access.saved(directory)
    if args.action == "add" and selection:
        from control_plane.sandbox import forge_access_config

        access = forge_access_config.parse({"access": json.loads(selection[0])})[
            "access"
        ]
        repository_access.validate_aliases(
            access, repository_access.aliases(directory) | {args.alias}
        )
        if not (directory / team.POLICY).is_file():
            raise ValueError("Forgejo access rules require a sandbox team.")
    repository = admission(
        forge, args.alias, operation, importing=args.action == "add", access=access
    )
    with TemporaryDirectory() as temp:
        if args.action == "add":
            add(repository, Path(temp), args.base, args.bundle)
            if repository.owner == team.ORGANIZATION:
                print(
                    "Connecting the repository to the Paperclip project...", flush=True
                )
                from control_plane.sandbox import access_check

                with team.deployment_lock(PRIVATE):
                    repository_access.configure(directory, forge, access, args.alias)
                    organization.protect(
                        forge,
                        args.alias,
                        preserve=repository.actions,
                        merger=organization.merger_login(PRIVATE),
                    )
                # Don't hold the lock here. Each hire waits for the capacity service,
                # which needs this lock in its own process to add the worker.
                organization.enroll(directory, forge, args.alias)
                with team.deployment_lock(PRIVATE):
                    repository_access.configure(directory, forge, access)
                    repository_access.refresh(directory, forge)
                    access_check.apply(PRIVATE, args.port)
                finish_board()
                print(f"Linked {repository.owner}/{args.alias} to the Sandbox project.")
        elif args.action == "sync":
            if len(selection) not in (1, 2):
                parser.error("Sync requires a commit and an optional pending commit.")
            head = oid(selection[0])
            pending = oid(selection[1]) if len(selection) == 2 else None
            print(
                json.dumps(
                    sync(
                        repository, Path(temp), args.base, (head, pending), args.bundle
                    )
                )
            )
        elif args.action == "check":
            print(json.dumps(check_result(repository, args.base)))
        elif args.action == "head":
            print(json.dumps(main_head(repository, Path(temp))))
        else:
            if len(selection) != 2:
                parser.error("Export requires a branch and expected commit.")
            branch, expected = selection
            export(
                repository, Path(temp), args.base, (branch, oid(expected)), args.bundle
            )


if __name__ == "__main__":
    main()
