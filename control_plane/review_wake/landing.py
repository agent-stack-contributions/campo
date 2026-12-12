"""Tell the pull request tracker who lands an approved head; never merge here."""

import re
import shlex
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from control_plane.review_wake import board, merge, states

EXPORT = "campo:ready-to-export"
STAMP = re.compile(r"\n\n<!-- campo:export-head:([0-9a-f]{40,64}) -->$")
LEGACY = re.compile(r"Land PR #(\d+) at ([0-9a-f]{12})$")


@dataclass(frozen=True)
class Mode:
    """The owner lands all heads in export mode, or just gated paths in merge mode."""

    kind: Literal["merge", "export"] = "export"
    sandbox: str = "<name>"
    owner_globs: tuple[str, ...] = merge.OWNER_GATED
    sweep_stamp: Path | None = None


def facts_for(
    forge: board.Call, pages: Callable[..., Any], path: str, facts: merge.Facts
) -> merge.Facts:
    """Read mergeability and changed paths for the same head as the reviews and check."""
    head = states.head_of(facts.pull)
    files = pages(forge, path + "/files")
    latest = forge(path)
    if latest.get("state") != "open" or states.head_of(latest) != head:
        raise ValueError("pull request changed while reading its files")
    return merge.Facts(latest, facts.reviews, facts.statuses, files, facts.owner_globs)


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


def _mark(api: board.Call, company: str, task: board.Head, note: str) -> None:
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


def update(api: board.Call, target: Any, task: board.Head, facts: merge.Facts) -> None:
    """Mark export readiness, or tell the owner that the merge timer takes over."""
    mode = target.landing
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


def clear(api: board.Call, company: str, task: board.Head) -> None:
    """Remove a marker when this head is no longer ready."""
    _mark(api, company, task, "")


def sweep(api: board.Call, target: Any, stamp: Path | None) -> None:
    """Once per configured project/repository, close legacy tasks, even for closed PRs."""
    scope = f"{target.company_id}/{target.project_id}/{target.slug}\n"
    if stamp and stamp.is_file() and stamp.read_text() == scope:
        return
    rows = board.list_issues(api, target.company_id, {"projectId": target.project_id})
    for row in rows:
        if (
            row.get("projectId") != target.project_id
            or row.get("status") in states.DONE
        ):
            continue
        match = LEGACY.fullmatch(str(row.get("title") or ""))
        if not match or not row.get("parentId"):
            continue
        prefix = f"Pull request #{match[1]} of `{target.slug}` is at commit `{match[2]}"
        if not str(row.get("description") or "").startswith(prefix):
            continue
        board.comment_once(
            api,
            row["id"],
            f"Superseded. Follow the tracker. If the owner needs to land this change, look for `{EXPORT}`.",
            "campo:review-wake:land-task-superseded",
        )
        api(f"/api/issues/{row['id']}", {"status": "done"}, "PATCH")
    if stamp:
        stamp.write_text(scope)
