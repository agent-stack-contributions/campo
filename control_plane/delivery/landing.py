"""Tell the pull request tracker who lands an approved head; never merge here."""

import re
import shlex
from dataclasses import dataclass
from typing import Any, Literal

from control_plane.delivery import board, heads, merge, states
from control_plane.git_provider import GitProvider

EXPORT = "campo:ready-to-export"
STAMP = re.compile(r"\n\n<!-- campo:export-head:([0-9a-f]{40,64}) -->$")


@dataclass(frozen=True)
class Mode:
    """GitHub applies branch rules; sandbox heads use export or merge."""

    kind: Literal["merge", "export", "github"] = "export"
    sandbox: str = "<name>"
    owner_globs: tuple[str, ...] = merge.OWNER_GATED


def needs_files(mode: Mode, verdict: states.Verdict, facts: merge.Facts) -> bool:
    """Only sandbox handoffs need a local decision about owner-held paths."""
    return (
        mode.kind != "github"
        and verdict.state == states.APPROVED
        and states.check(facts.statuses, states.head_of(facts.pull)) == "success"
    )


def facts_for(
    provider: GitProvider, owner: str, repo: str, facts: merge.Facts
) -> merge.Facts:
    """Read mergeability and changed paths for the same head as the reviews and check."""
    head = states.head_of(facts.pull)
    number = int(facts.pull["number"])
    files = provider.list_files(owner, repo, number)
    latest = provider.get_pull(owner, repo, number)
    if latest.get("state") != "open" or states.head_of(latest) != head:
        raise ValueError("pull request changed while reading its files")
    return merge.Facts(
        latest,
        facts.reviews,
        facts.statuses,
        files,
        facts.owner_globs,
        facts.inactive_reviewers,
    )


def _export_note(mode: Mode, slug: str, facts: merge.Facts) -> str:
    repo = slug.partition("/")[2]
    branch = facts.pull["head"]["ref"]
    head = states.head_of(facts.pull)
    command = shlex.join(
        [
            "./campo",
            "sandbox",
            "repo",
            "export",
            mode.sandbox,
            "--ref",
            f"{repo}={branch}",
            "--expect",
            f"{repo}={head}",
            "--out",
            f"../campo-handoff-pr-{facts.pull['number']}-{head[:12]}",
        ]
    )
    paths = merge.touched(facts.files, facts.owner_globs)
    owned = (
        "\n\nPaths that need the owner:\n\n"
        + "\n".join(f"    {path!r}" for path in paths)
        if paths
        else ""
    )
    return f"Ready to export at `{head}`. Run on the host:\n\n    {command}{owned}"


def _mark(api: board.Call, company: str, task: heads.Head, note: str) -> None:
    path = f"/api/issues/{task.where['id']}"
    if not note and not STAMP.search(str(task.where.get("description") or "")):
        return
    issue = api(path)
    description = str(issue.get("description") or "")
    old = STAMP.search(description)
    if old is None and not note:
        return
    labels = f"/api/companies/{company}/labels"
    label = next((row for row in api(labels) or [] if row["name"] == EXPORT), None)
    if label is None and note:
        label = api(labels, {"name": EXPORT, "color": "#2E7D32"})
    label_ids = list(issue.get("labelIds") or [])
    clean = [value for value in label_ids if not label or value != label["id"]]
    if old and old[1] != task.head:
        board.comment_once(
            api,
            issue["id"],
            f"Export at `{old[1]}` was superseded by `{task.head}`. Use only a command for the current head.",
            task.stamp(f"export-supersedes-{old[1]}"),
        )
        description = description[: old.start()]
        api(path, {"labelIds": clean, "description": description}, "PATCH")
        label_ids = clean
    original = description
    if note and label:
        board.comment_once(api, issue["id"], note, task.stamp("export"))
        description = (
            STAMP.sub("", description) + f"\n\n<!-- campo:export-head:{task.head} -->"
        )
        desired = [*clean, label["id"]] if label["id"] not in label_ids else label_ids
    else:
        desired = clean
    if desired != label_ids or description != original:
        api(path, {"labelIds": desired, "description": description}, "PATCH")


def update(api: board.Call, target: Any, task: heads.Head, facts: merge.Facts) -> None:
    """Record the review on GitHub trackers or prepare a sandbox handoff."""
    mode = target.landing
    if mode.kind == "github":
        clear(api, target.company_id, task)
        board.comment_once(
            api,
            task.where["id"],
            f"Review approval recorded at `{task.head}`. This is not permission "
            "to merge. GitHub enforces the configured branch rules. "
            "Verify required checks and code-owner review there.",
            task.stamp("github-review"),
        )
        return
    owned = merge.touched(facts.files, mode.owner_globs)
    exporting = mode.kind == "export" or bool(owned)
    slug = target.slug
    note = ""
    if exporting and merge.ready(facts, repository=slug, for_export=True).ok:
        note = _export_note(mode, slug, facts)
    _mark(api, target.company_id, task, note)
    if mode.kind == "merge" and not owned:
        board.comment_once(
            api,
            task.where["id"],
            f"Approved at `{task.head}`. `campo-merge` lands it once `campo/check` is green.",
            task.stamp("merge-approved"),
        )


def clear(api: board.Call, company: str, task: heads.Head) -> None:
    """Remove a marker when this head is no longer ready."""
    _mark(api, company, task, "")
