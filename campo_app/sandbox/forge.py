"""Import and export commits through the sandbox Forgejo instance."""

import argparse
import json
import os
import sys
from dataclasses import dataclass
from itertools import count
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from campo_app.sandbox import lead_access, organization, sync_review, team
from campo_app.sandbox.handoff import BASE_REF, RESULT_REF, git, name, oid
from campo_app.sandbox.install import PRIVATE, guarded_network, require_guest
from campo_app.sandbox.services import Api, ApiError, wait, wait_for_http

PROTECTION = {
    "enable_push": False,
    "enable_push_whitelist": False,
    "required_approvals": 1,
    "dismiss_stale_approvals": True,
    "ignore_stale_approvals": False,
    "block_on_rejected_reviews": True,
    "apply_to_admins": True,
}


def local_forge(port: int) -> Api:
    require_guest()
    forge = Api(f"http://127.0.0.1:{port}")
    forge.authenticate("owner", (PRIVATE / "forgejo-password").read_text().strip())
    wait_for_http(forge, "/api/v1/user")
    return forge


@dataclass(frozen=True)
class Repository:
    api: Api
    alias: str
    operation: str
    owner: str = "owner"
    # The team directory whose Paperclip lead reviews syncs. None without a team.
    review: Path | None = None

    @property
    def route(self) -> str:
        return f"/api/v1/repos/{self.owner}/{self.alias}"

    @property
    def marker(self) -> str:
        return f"Campo repository handoff {self.operation}"

    @property
    def origin(self) -> str:
        return f"{self.api.origin}/{self.owner}/{self.alias}.git"

    @property
    def headers(self) -> str:
        return "Authorization: " + self.api.headers["Authorization"]

    def require_owned(self) -> dict[str, Any]:
        saved = self.api.object(self.route)
        if (
            saved.get("description") != self.marker
            or saved.get("full_name") != f"{self.owner}/{self.alias}"
            or saved.get("default_branch") != "main"
            or saved.get("private") is not True
            or saved.get("mirror") is not False
            or saved.get("fork") is not False
        ):
            raise ValueError(
                f"Forgejo repository {self.alias} does not belong to this import."
            )
        return saved

    def prepare(self) -> None:
        try:
            saved = self.require_owned()
        except ApiError as error:
            if error.status != 404:
                raise
            route = (
                "/api/v1/user/repos"
                if self.owner == "owner"
                else f"/api/v1/orgs/{self.owner}/repos"
            )
            self.api.call(
                route,
                {
                    "name": self.alias,
                    "description": self.marker,
                    "default_branch": "main",
                    "private": True,
                    "auto_init": False,
                },
            )
            saved = self.require_owned()
        if saved.get("has_actions") is not False:
            self.api.call(self.route, {"has_actions": False}, method="PATCH")
        self.require_actions_disabled()

    def require_actions_disabled(self) -> None:
        if self.require_owned().get("has_actions") is not False:
            raise RuntimeError(f"Forgejo Actions are still enabled for {self.alias}.")

    def protect(self, *, create: bool = False) -> None:
        endpoint = self.route + "/branch_protections/main"
        try:
            saved = self.api.object(endpoint)
        except ApiError as error:
            if error.status != 404 or not create:
                raise
            self.api.call(
                self.route + "/branch_protections", {"rule_name": "main", **PROTECTION}
            )
            saved = self.api.object(endpoint)
        if saved.get("rule_name") != "main" or any(
            saved.get(field) != expected for field, expected in PROTECTION.items()
        ):
            raise RuntimeError(
                f"Forgejo main protection does not match for {self.alias}."
            )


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
    repository.require_actions_disabled()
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


def sync(
    repository: Repository,
    scratch: Path,
    base: str,
    selection: tuple[str, str | None],
    bundle: Path,
) -> dict[str, Any]:
    """Propose a fast-forward of main, then merge it once a teammate approves."""
    head, pending = selection
    repository.require_actions_disabled()
    repository.protect()
    import_bundle(scratch, head, bundle)
    main = current_main(repository, scratch)
    if not git_ancestor(scratch, base, head):
        raise ValueError("The requested revision does not contain the imported base.")
    if pending and pending != head:
        previous = sync_pull(repository, pending)
        if previous is None or previous["state"] != "closed" or previous["merged"]:
            raise ValueError(
                "Confirm the previous sync or close its Forgejo pull request "
                "before proposing another revision."
            )
    if main == head:
        return {"merged": True, "head": head}
    if not git_ancestor(scratch, main, head):
        raise ValueError(diverged(repository, scratch, head))
    pull = sync_pull(repository, head)
    if pull is not None and pull["state"] == "closed":
        if pull["merged"]:
            raise RuntimeError("The merged sync revision does not match Forgejo main.")
        return {"merged": False, "closed": True, "head": head}
    return advance(repository, scratch, main, head, pull)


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
        "task": issue["identifier"] if issue else None,
    }


def proposal(
    repository: Repository, scratch: Path, head: str, pull: dict[str, Any] | None
) -> dict[str, Any]:
    """The open pull request that proposes the sync, created on the first run."""
    if pull is None:
        branch = f"campo-sync/{head}"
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
    reviews: list[dict[str, Any]] = repository.api.call(
        f"{repository.route}/pulls/{pull['number']}/reviews"
    )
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


def sync_pull(repository: Repository, head: str) -> dict[str, Any] | None:
    branch = f"campo-sync/{head}"
    closed = None
    for page in count(1):
        rows: list[dict[str, Any]] = repository.api.call(
            f"{repository.route}/pulls?state=all&limit=50&page={page}"
        )
        if not rows:
            return closed
        for row in rows:
            if row["head"]["ref"] == branch and row["base"]["ref"] == "main":
                if row["head"]["sha"] != head:
                    raise RuntimeError(
                        "The Forgejo pull request does not match the imported revision."
                    )
                if row["state"] == "open":
                    return row
                if row["state"] == "closed" and closed is None:
                    closed = row
    return None


def git_ancestor(scratch: Path, base: str, head: str) -> bool:
    if (
        git(scratch, "cat-file", "--batch-check", message=base + "\n")
        == f"{base} missing"
    ):
        return False
    return base in git(scratch, "merge-base", "--all", base, head).splitlines()


def export(
    repository: Repository,
    scratch: Path,
    base: str,
    selection: tuple[str, str],
    bundle: Path,
) -> None:
    branch, expected = selection
    repository.require_actions_disabled()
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
    git(scratch, "merge-base", "--is-ancestor", base, head)
    git(scratch, "update-ref", BASE_REF, base)
    git(scratch, "bundle", "create", str(bundle), BASE_REF, RESULT_REF)


def admission(api: Api, alias: str, operation: str, *, importing: bool) -> Repository:
    directory = PRIVATE / "team"
    repository = Repository(api, alias, operation)
    if not (directory / "hermes-profile-policy.json").is_file():
        return repository
    admitted = team.admitted_repository(directory)
    if admitted not in (None, alias):
        return repository
    if admitted is None:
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
    return Repository(api, alias, operation, owner=team.ORGANIZATION, review=directory)


def lock() -> None:
    require_guest()
    guarded_network(offline=True)


def finish_board() -> None:
    from campo_app.sandbox import board, guest, install

    if (PRIVATE / board.ENABLED).is_file():
        board.reconcile(guest.inventory(), guest.tools_for(install.ROOT))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["add", "sync", "export"])
    parser.add_argument("port", type=int)
    parser.add_argument("alias", type=name)
    parser.add_argument("base", type=oid)
    parser.add_argument("bundle", type=Path)
    args = parser.parse_args()
    operation, *selection = json.load(sys.stdin)
    os.umask(0o077)
    forge = local_forge(args.port)
    repository = admission(forge, args.alias, operation, importing=args.action == "add")
    with TemporaryDirectory() as temp:
        if args.action == "add":
            add(repository, Path(temp), args.base, args.bundle)
            if repository.owner == team.ORGANIZATION:
                print(
                    "Connecting the repository to the Paperclip project...", flush=True
                )
                team.admit_repository(PRIVATE / "team", forge, args.alias)
                organization.protect(forge, args.alias)
                lead_access.enroll(PRIVATE / "team", forge, args.alias)
                organization.enroll(PRIVATE / "team", forge, args.alias)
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
        else:
            if len(selection) != 2:
                parser.error("Export requires a branch and expected commit.")
            branch, expected = selection
            export(
                repository, Path(temp), args.base, (branch, oid(expected)), args.bundle
            )


if __name__ == "__main__":
    main()
