"""Decide why a merged pull request must wait or stay private. Never publish."""

import json
import re
import runpy
from dataclasses import dataclass, replace
from datetime import datetime
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from control_plane.clients.forgejo import ForgejoClient
from control_plane.delivery import policy
from control_plane.sandbox import publish_plan as plan
from control_plane.sandbox import publish_scan as redaction
from control_plane.sandbox.handoff import git, oid
from control_plane.sandbox.publish_evidence import Evidence, Hold, Rules, evidence
from control_plane.sandbox.sync_join import tree

ROOT = Path(__file__).resolve().parents[2]


@dataclass(frozen=True)
class Host:
    rules: Rules
    upstream: str
    name: str
    email: str
    extra_holds: tuple[str, ...]
    denylist: redaction.Denylist


@dataclass(frozen=True)
class Request:
    snapshot: Path
    target: plan.Target
    source: plan.Source
    # Host-supplied public wording, not the Forgejo title or description.
    public_title: str


def reference(pull: dict[str, Any], source: plan.Source, upstream: str) -> str:
    if (
        pull["merge_commit_sha"] != source.merge
        or pull["head"]["sha"] != source.head
        or pull["number"] != source.number
    ):
        raise Hold("Pull request changed during the checks.")
    body = pull["body"]
    labels = [label["name"] for label in pull["labels"]]
    if re.search(
        r"(?i)security|embargo|vulnerabilit|\bCVE-",
        "\n".join([body, pull["title"], *labels]),
    ):
        raise Hold("Security or embargo marker.")
    fields = [line.strip() for line in body.splitlines() if line.strip()]
    if fields.count("Safe to publish: yes") != 1 or any(
        line.lower().startswith("safe to publish") and line != "Safe to publish: yes"
        for line in fields
    ):
        raise Hold("Missing or conflicting safe to publish field.")
    # Never infer completion from free text or local task numbers.
    fields.remove("Safe to publish: yes")
    complete = fields == [f"Closes {upstream}#{source.issue}"]
    return ("Closes" if complete else "Part of") + f" #{source.issue}"


def public_commit(repo: Path, report: plan.Preview, host: Host) -> str:
    if not re.fullmatch(r"[A-Za-z][A-Za-z .-]*", host.name) or not re.fullmatch(
        r"[\w.+-]+@[\w.-]+", host.email
    ):
        raise Hold("Invalid public identity.")
    base = report.history.base
    commit = oid(
        git(
            repo,
            "-c",
            f"user.name={host.name}",
            "-c",
            f"user.email={host.email}",
            "commit-tree",
            tree(repo, report.commit),
            "-p",
            base,
            "-m",
            report.title,
        )
    )
    if git(repo, "rev-list", "--parents", commit, "^" + base) != f"{commit} {base}":
        raise Hold("Expected exactly one commit on the pinned base.")
    return commit


def owner_paths(repo: Path, base: str, commit: str, extra: tuple[str, ...]) -> None:
    # Only load installed host code. A different upstream matcher needs review.
    for path in (
        ".github/owner_approval.py",
        "control_plane/sandbox/update_protected.py",
    ):
        if git(repo, "show", f"{base}:{path}", raw=True) != (ROOT / path).read_text():
            raise Hold("Unknown upstream owner policy version.")
    owner = runpy.run_path(str(ROOT / ".github/owner_approval.py"))
    rules = owner_rules(repo, base, owner)
    rows = owner["changes"](base, commit, read=partial(git, repo, raw=True))
    if not rows:
        raise Hold("Empty candidate.")
    for row in rows:
        if owner["held"](row, rules):
            raise Hold("GitHub owner review required.")
        for path in (row["path"], row.get("previous_path", row["path"])):
            if policy.gated(path) or any(
                owner["matches"](path, pattern) for pattern in extra
            ):
                raise Hold("Host disclosure hold list.")


def owner_rules(repo: Path, base: str, owner: dict[str, Any]) -> dict[str, Any]:
    rules: dict[str, Any] = json.loads(
        git(repo, "show", f"{base}:.github/owner-review-policy.json")
    )
    if (
        set(rules) != {"owner_login", "merge_paths", "owner_review_paths"}
        or not rules["owner_login"]
    ):
        raise Hold("Unknown owner policy format.")
    for key in ("merge_paths", "owner_review_paths"):
        if (
            not isinstance(rules[key], list)
            or not rules[key]
            or not all(isinstance(item, str) and item for item in rules[key])
        ):
            raise Hold("Invalid owner path list.")
    owners = git(repo, "show", f"{base}:.github/CODEOWNERS")
    for line in owners.splitlines():
        parts = line.partition("#")[0].split()
        if parts and (
            len(parts) != 2
            or parts[1] != "@" + rules["owner_login"]
            or re.search(r"[!\[\]\\]", parts[0])
        ):
            raise Hold("Unknown code owner rule.")
    rules["codeowners_paths"] = owner["named_owner_patterns"](owners)
    if not rules["codeowners_paths"]:
        raise Hold("Missing named code owners.")
    return rules


def inspect_candidate(repo: Path, report: plan.Preview, host: Host, limit: int) -> None:
    base = report.history.base
    commit = public_commit(repo, report, host)
    owner_paths(repo, base, commit, host.extra_holds)
    texts = [
        redaction.Text("title", report.title),
        redaction.Text("body", report.body),
        redaction.Text("branch", f"proposal/{report.history.source.number}"),
        redaction.Text("commit", git(repo, "cat-file", "commit", commit, raw=True)),
    ]
    paths = git(
        repo, "diff", "--no-renames", "--name-only", "-z", base, commit, raw=True
    ).split("\0")[:-1]
    if set(paths) != set(report.paths):
        raise Hold("Replay changed the file list.")
    for path in paths:
        texts.extend(redaction.changed_text(repo, base, commit, path, limit))
    redaction.scan(repo, base, host.denylist, texts)


def inspect_request(client: ForgejoClient, host: Host, request: Request) -> None:
    source = request.source
    if (
        not re.fullmatch(r"[\w.-]+/[\w.-]+", host.upstream)
        or type(source.issue) is not int
        or source.issue < 1
    ):
        raise Hold("Missing public repository or issue number.")
    title = request.public_title
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9 ,.-]*", title) or re.search(
        r"(?i)\b(?:clos(?:e[sd]?|ing)|fix(?:es|ed|ing)?|resolv(?:e[sd]?|ing))\b", title
    ):
        raise Hold("Supply a plain public title without mentions or closing keywords.")
    pull = client.call(f"/repos/{host.rules.repository}/pulls/{source.number}")
    body = reference(pull, source, host.upstream)
    with TemporaryDirectory() as temp:
        repo = Path(temp) / "candidate.git"
        report = plan.preview(
            request.snapshot,
            replace(source, title=title, description=""),
            request.target,
            repo,
        )
        if report.hold:
            raise Hold("Cannot replay the patch or prepare the public title.")
        report.body = body
        inspect_candidate(repo, report, host, request.target.max_bytes)


def decide(
    client: ForgejoClient, host: Host, request: Request, now: datetime
) -> Evidence:
    result = evidence(
        client,
        host.rules,
        request.snapshot,
        plan.History(request.source, request.target.base),
        now,
    )
    if result.hold or result.wait:
        return result
    try:
        inspect_request(client, host, request)
    except Hold as error:
        return replace(result, hold=str(error))
    except (
        OSError,
        ValueError,
        TypeError,
        RuntimeError,
        IndexError,
        KeyError,
        AttributeError,
        OverflowError,
    ):
        return replace(
            result,
            hold="Incomplete public policy, unreadable file or failed candidate check.",
        )
    # No approved isolation environment yet. Never run candidate tools here.
    return replace(result, hold="Host checks require an approved isolated environment.")
