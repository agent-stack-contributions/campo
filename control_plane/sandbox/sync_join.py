"""Join sandbox history to incoming history that repeats it under other commits.

Work merged in sandbox Forgejo can be published elsewhere as new, cleaned-up commits.
Forgejo main then can't fast-forward to them. The joining commit keeps both histories as
parents and takes its content from the incoming commit, so main moves forward without a
forced push. Anything only the sandbox has would leave main's content, so it's listed in
the command output, the pull request and the review task before anyone approves.
"""

from pathlib import Path
from typing import Any

from control_plane.sandbox.forge_repo import Repository
from control_plane.sandbox.handoff import git, oid

MAIN_REF = "refs/campo/forgejo-main"
SHOWN = 200


def branch_name(head: str, main: str | None = None) -> str:
    # The main commit is part of a join's branch name: once main moves, the old joining
    # commit can't fast-forward, and a new pull request replaces it.
    return f"campo-sync/{head}" + (f"-join-{main}" if main else "")


def sync_pulls(repository: Repository, head: str) -> list[dict[str, Any]]:
    """Every pull request that proposes this revision, joined or not."""
    exact = branch_name(head)
    return [
        row
        for row in repository.pages("/pulls?state=all")
        if row["base"]["ref"] == "main"
        and (
            row["head"]["ref"] == exact
            or row["head"]["ref"].startswith(exact + "-join-")
        )
    ]


def preferred(rows: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The open pull request, else a merged one, else a closed one."""
    return min(
        rows,
        key=lambda row: (row["state"] != "open", not row.get("merged")),
        default=None,
    )


def fetch_main(repository: Repository, scratch: Path) -> None:
    git(
        scratch,
        "fetch",
        "--no-tags",
        "--",
        repository.origin,
        f"refs/heads/main:{MAIN_REF}",
        headers=repository.headers,
    )


def tree(scratch: Path, commit: str) -> str:
    return git(scratch, "rev-parse", "--verify", commit + "^{tree}")


def lacking(scratch: Path, main: str, head: str) -> tuple[list[str], list[str]]:
    """Sandbox changes that head's content doesn't have: files, then their commits.

    A three-way merge compares content, so work that head repeats under other commits
    doesn't count. Whatever the merge would still add to head is only in the sandbox.
    """
    merged, *conflicts = git(
        scratch,
        "merge-tree",
        "--write-tree",
        "--name-only",
        "--no-messages",
        "-z",
        main,
        head,
        accept=(0, 1),  # 1 means both sides changed the same lines
    ).split("\0")
    fields = git(
        scratch,
        "diff",
        "--name-status",
        "--no-renames",
        "-z",
        head,
        oid(merged),
        raw=True,
    ).split("\0")[:-1]
    kinds = {
        "A": "added in the sandbox, missing",
        "D": "deleted in the sandbox, still present",
    }
    changes = {
        path: kinds.get(status, "changed in the sandbox, missing")
        for status, path in zip(fields[::2], fields[1::2], strict=True)
    }
    changes |= {path: "changed differently on both sides" for path in conflicts if path}
    if not changes:
        return [], []
    commits = git(
        scratch,
        "--literal-pathspecs",
        "log",
        "--no-merges",
        "--format=%h %s",
        f"{head}..{main}",
        "--",
        *sorted(changes)[:SHOWN],
    )
    files = [f"{printable(path)} ({kind})" for path, kind in sorted(changes.items())]
    return files, [printable(line) for line in commits.splitlines()]


def printable(text: str) -> str:
    # Names and subjects reach a terminal and Markdown; keep each on its own line.
    return text if text.isprintable() else repr(text)


def describe(files: list[str], commits: list[str]) -> str:
    if not files:
        return "The incoming content has every sandbox change."

    def block(rows: list[str]) -> str:
        more = [f"and {len(rows) - SHOWN} more"] if len(rows) > SHOWN else []
        return "".join(f"\n    {row}" for row in rows[:SHOWN] + more)

    return (
        f"The incoming content lacks sandbox changes in {len(files)} file(s). "
        "Merging removes them from main's content (the commits stay in history):\n"
        f"{block(files)}\n\nSandbox commits that touched these files:\n"
        f"{block(commits)}\n\n"
        "To keep them, close the pull request, export them with "
        "`campo sandbox repo export`, bring them into your checkout and sync from there."
    )


def commit(scratch: Path, main: str, head: str) -> str:
    """Write the joining commit. The same two parents always give the same commit."""
    when = git(scratch, "show", "--no-patch", "--format=%ct", head)
    signature = f"Campo repository sync <sync@campo.invalid> {when} +0000"
    return git(
        scratch,
        "hash-object",
        "-t",
        "commit",
        "-w",
        "--stdin",
        message=(
            f"tree {tree(scratch, head)}\nparent {main}\nparent {head}\n"
            f"author {signature}\ncommitter {signature}\n\n"
            f"Join incoming {head[:12]} with sandbox main {main[:12]}\n\n"
            "The content equals the incoming commit. Both histories stay reachable.\n"
        ),
    )


def close_replaced(repository: Repository, rows: list[dict[str, Any]]) -> None:
    for row in rows:
        if row["state"] == "open":
            repository.api.call(
                f"{repository.route}/pulls/{row['number']}",
                {"state": "closed"},
                method="PATCH",
            )


def propose(
    repository: Repository, scratch: Path, main: str, head: str, report: str
) -> dict[str, Any]:
    """The pull request for joining head to main, created on the first run."""
    branch = branch_name(head, main)
    rows = sync_pulls(repository, head)
    pull = preferred([row for row in rows if row["head"]["ref"] == branch])
    if pull is None:
        close_replaced(repository, rows)
        joined = commit(scratch, main, head)
        git(
            scratch,
            "push",
            "--",
            repository.origin,
            f"{joined}:refs/heads/{branch}",
            headers=repository.headers,
        )
        pull = repository.api.call(
            f"{repository.route}/pulls",
            {
                "head": branch,
                "base": "main",
                "title": f"Sync imported source to {head[:12]} by joining histories",
                "body": (
                    "Main can't fast-forward to the owner's commit, so this joining "
                    "commit keeps both histories and takes the owner's content. Review "
                    "and approve it, or request changes. The owner's next `campo "
                    f"sandbox repo sync` merges it once approved.\n\n{report}"
                ),
            },
        )
    elif pull["state"] == "open":
        verify(repository, scratch, pull, main, head)
    return pull


def verify(
    repository: Repository,
    scratch: Path,
    pull: dict[str, Any],
    main: str,
    head: str,
) -> None:
    """Refuse a pull request whose commit isn't the join that was reported."""
    git(
        scratch,
        "fetch",
        "--no-tags",
        "--",
        repository.origin,
        f"refs/heads/{pull['head']['ref']}",
        headers=repository.headers,
    )
    found = git(scratch, "show", "--no-patch", "--format=%H %T %P", "FETCH_HEAD")
    if found != f"{pull['head']['sha']} {tree(scratch, head)} {main} {head}":
        raise RuntimeError(
            "The Forgejo pull request does not match the imported revision."
        )
