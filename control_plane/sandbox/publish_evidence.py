"""Check a merged pull request. Passing is not permission to publish."""

import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from control_plane.clients.forgejo import ForgejoClient, paginate
from control_plane.clients.http import ClientError
from control_plane.delivery import policy, states
from control_plane.sandbox import publish_plan as plan
from control_plane.sandbox.handoff import GitError, git, oid
from control_plane.sandbox.sync_join import tree


@dataclass(frozen=True)
class Rules:
    repository: str
    reviewers: frozenset[str]
    verifier: str
    # Recent merge checks took up to 4 h 47 min, so 6 h leaves room for queue
    # delays before a pending campo/check is treated as a failure. While the
    # wait has not elapsed, evidence() reports Evidence(wait=...) and the
    # caller waits; once it has elapsed, the same pending check raises Hold
    # ("Missing or pending campo/check ...") and nothing is prepared. Before
    # changing this, re-check the slowest recent merge checks and keep the
    # boundary covered by test_checks (wait at 5 h, hold at 6 h).
    wait: timedelta = timedelta(hours=6)


# One year caps wait_hours so a typo cannot overflow timedelta(hours=...)
# (OverflowError) or defer a hold indefinitely; parse_config rejects values
# above it with ValueError like other bad config, as github_sync does for
# MAX_QUIET_HOURS. Test the boundary and a huge value in test_parse_config_wait.
MAX_WAIT_HOURS = 8760


def parse_config(data: dict[str, Any]) -> Rules:
    reviewers = data["reviewers"]
    verifier = data["verifier"]
    slug = data["repository"]
    if (
        not isinstance(reviewers, list)
        or not reviewers
        or not all(
            isinstance(name, str) and re.fullmatch(r"[a-zA-Z0-9_.-]+", name)
            for name in [*reviewers, verifier]
        )
    ):
        raise ValueError("Configure reviewer and verifier accounts.")
    if not re.fullmatch(r"[\w-][\w.-]*/[\w-][\w.-]*", slug):
        raise ValueError("Configure one Forgejo repository.")
    rules = Rules(slug, frozenset(reviewers), verifier)
    if "wait_hours" not in data:
        return rules
    hours = data["wait_hours"]
    if type(hours) is not int or not 0 <= hours <= MAX_WAIT_HOURS:
        raise ValueError(f"Use a number of hours from 0 to {MAX_WAIT_HOURS}.")
    return Rules(slug, rules.reviewers, verifier, timedelta(hours=hours))


@dataclass(frozen=True)
class Evidence:
    hold: str = ""
    wait: str = ""
    later_merges: tuple[str, ...] = ()


class Hold(ValueError):
    """Only fixed, private-data-free reasons reach the operator."""


def presence(snapshot: Path, report: plan.Preview) -> tuple[str, ...]:
    history = report.history
    main, parent, merge = history.main, history.parent, history.source.merge
    args = ("merge-tree", "--write-tree", f"--merge-base={parent}")
    expected = tree(snapshot, main)
    try:
        result = git(snapshot, *args, main, merge)
    except GitError as error:
        if error.returncode != 1:
            raise
    else:
        if result != expected:
            raise Hold("Some of the change is gone from main.")
        return ()
    # Keep the Git check for missing changes outside the conflict. Inside it,
    # -X ours hides adjacent reverts, so also compare the changed lines.
    if git(snapshot, *args, "-X", "ours", main, merge) != expected:
        raise Hold("A later edit did not keep the whole change.")
    if _reverted(snapshot, report):
        raise Hold("A later edit may have reverted part of the change.")
    # Compare each commit with its first parent, not the side branch history.
    # Include non-merge commits (such as squash merges or direct commits) so
    # conflicting changes on main are never silently omitted.
    return tuple(
        git(
            snapshot,
            "--literal-pathspecs",
            "log",
            "--format=%H",
            "--first-parent",
            f"{merge}..{main}",
            "--",
            *report.paths,
        ).splitlines()
    )


@dataclass(frozen=True)
class Hunk:
    old: range
    new: range
    removed: set[str]
    added: set[str]


def _span(start: str, count: str) -> range:
    return range(int(start), int(start) + int(count or 1))


def _hunks(snapshot: Path, start: str, end: str, path: str) -> list[Hunk]:
    # Parse raw, uncolored changes for one path: local diff settings can shift
    # line numbers or hide headers, making edits look absent. Before relaxing
    # these flags, retest adjacent reverts and binary edits with those settings on.
    patch = git(
        snapshot,
        "--literal-pathspecs",
        "diff",
        "--no-ext-diff",
        "--no-textconv",
        "--no-renames",
        "--no-color",
        "--unified=0",
        "--inter-hunk-context=0",
        start,
        end,
        "--",
        path,
        raw=True,
    )
    if "\nBinary files " in patch:
        raise Hold("Cannot compare a later binary edit line by line.")
    hunks = []
    for block in patch.split("\n@@ ")[1:]:
        header, _, body = block.partition("\n")
        match = re.match(r"-(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@", header)
        if not match:
            raise Hold("Cannot read the changes to a file.")
        old, deleted, new, inserted = match.groups("")
        lines = body.split("\n")
        hunks.append(
            Hunk(
                _span(old, deleted),
                _span(new, inserted),
                {line[1:] for line in lines if line.startswith("-")},
                {line[1:] for line in lines if line.startswith("+")},
            )
        )
    return hunks


def _reverted(snapshot: Path, report: plan.Preview) -> bool:
    history = report.history
    merge = history.source.merge
    for path in report.paths:
        source = _hunks(snapshot, history.parent, merge, path)
        removed = {line for h in source for line in h.removed}
        # Both sets of line numbers refer to the merge, not to today's main.
        introduced = {number for h in source for number in h.new}
        for hunk in _hunks(snapshot, merge, history.main, path):
            if removed.intersection(hunk.added):
                return True
            # Only a one-for-one edit is unambiguous. Even a same-size block
            # can hide a deletion beside an unrelated insertion.
            if (len(hunk.old), len(hunk.new)) != (1, 1) and not introduced.isdisjoint(
                hunk.old
            ):
                return True
    return False


def timestamp(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise Hold("Missing Forgejo time zone.")
    return parsed.astimezone(UTC)


def account(row: dict[str, Any], field: str) -> str:
    login = row[field]["login"]
    if not isinstance(login, str) or not login.strip():
        raise Hold("Missing Forgejo account.")
    return login


def _check_older_change_requests(rows: list[Any], head: str) -> None:
    """Only a newer live APPROVED on `head` clears an older REQUEST_CHANGES.

    Forgejo marks older reviews `stale: true` when a new commit is pushed
    without dismissing them, so a non-dismissed REQUEST_CHANGES on an older
    head stays unresolved even when `stale` is true.
    """
    older_requests: list[tuple[str, datetime, int]] = []
    head_approvals: dict[str, tuple[datetime, int]] = {}
    for row in rows:
        if row["dismissed"] or row["state"] not in states.VERDICTS:
            continue
        name = account(row, "user")
        key = (timestamp(row["submitted_at"]), row["id"])
        if row["state"] == "REQUEST_CHANGES" and row["commit_id"] != head:
            older_requests.append((name, key[0], key[1]))
        elif (
            row["state"] == "APPROVED" and row["commit_id"] == head and not row["stale"]
        ):
            if name not in head_approvals or key > head_approvals[name]:
                head_approvals[name] = key
    for name, submitted, row_id in older_requests:
        approval_key = head_approvals.get(name)
        if approval_key is None or (submitted, row_id) > approval_key:
            raise Hold("Unresolved change request on another head.")


def verify_reviews(
    pull: dict[str, Any], rows: list[Any], rules: Rules, report: plan.Preview
) -> datetime:
    author, merger = account(pull, "user"), account(pull, "merged_by")
    merged = timestamp(pull["merged_at"])
    head = report.history.source.head
    for row in rows:
        account(row, "user")
        if (
            type(row["stale"]) is not bool
            or type(row["dismissed"]) is not bool
            or row["state"]
            not in (*states.VERDICTS, "COMMENT", "PENDING", "REQUEST_REVIEW")
        ):
            raise Hold("Unknown Forgejo review state.")
        if row["state"] in states.VERDICTS:
            oid(row["commit_id"])
            row["submitted_at"] = timestamp(row["submitted_at"]).isoformat()
    _check_older_change_requests(rows, head)
    live = states.latest_per_reviewer(rows, head)
    if any(row["state"] == "REQUEST_CHANGES" for row in live):
        raise Hold("Outstanding change request.")
    approvals = {
        account(row, "user") for row in live if timestamp(row["submitted_at"]) < merged
    }
    if not any(
        states.independent(name, author, merger) for name in approvals & rules.reviewers
    ):
        raise Hold("Missing independent approval before merge.")
    # Sandbox provisioning fixes the Forgejo owner login to "owner"
    # (control_plane/sandbox/forge.py, forge_repo.py, runner_enroll.py RESERVED).
    # It is not configured in Rules because every sandbox shares that reserved
    # account; under ADR-001 decision 2, "owner" may also be the author or
    # merger (an independent reviewer in rules.reviewers is checked above).
    # If the provisioned owner login changes, update all four modules together
    # and retest test_gated_path_requires_owner_approval.
    if any(policy.gated(path) for path in report.paths) and "owner" not in approvals:
        raise Hold("Missing sandbox owner approval.")
    return merged


def listing(client: ForgejoClient, path: str) -> list[Any]:
    rows = paginate(client, path)
    ids = [row["id"] for row in rows]
    if any(type(key) is not int or key < 1 for key in ids) or len(set(ids)) != len(ids):
        raise Hold("Invalid or repeated Forgejo page.")
    return rows


def checked(rows: list[Any], sha: str, rules: Rules) -> bool:
    checks = []
    for row in rows:
        if row["context"] != states.CHECK:
            continue
        # Forgejo puts the commit in the status URL, not a commit_id field.
        expected = f"/api/v1/repos/{rules.repository}/statuses/{sha}"
        if (
            urlsplit(row["url"]).path != expected
            or account(row, "creator") != rules.verifier
        ):
            raise Hold("Wrong campo/check commit or verifier.")
        checks.append(row)
    if not checks:
        return False
    status = max(checks, key=lambda row: row["id"])["status"]
    if status not in ("pending", "success"):
        raise Hold("Failed or unknown campo/check result.")
    return str(status) == "success"


def evidence(
    client: ForgejoClient,
    rules: Rules,
    snapshot: Path,
    history: plan.History,
    now: datetime,
) -> Evidence:
    """Use a read-only Forgejo account and a freshly collected, validated bundle."""
    try:
        source = history.source
        history.parent = plan.first_parent(snapshot, history)
        report = plan.Preview(history)
        plan.changes(snapshot, report, plan.Target(snapshot, history.base).max_bytes)
        if git(
            snapshot, "merge-tree", "--write-tree", history.parent, source.head
        ) != tree(snapshot, source.merge):
            raise Hold("Merge differs from the automatic merge.")
        later = presence(snapshot, report)
        root = f"/repos/{rules.repository}"
        path = f"{root}/pulls/{source.number}"
        pull = client.call(path)
        if (
            pull["number"] != source.number
            or pull["merged"] is not True
            or pull["base"]["repo"]["full_name"] != rules.repository
            or pull["base"]["ref"] != "main"
            or pull["head"]["sha"] != source.head
            or pull["merge_commit_sha"] != source.merge
            or client.call(root + "/branches/main")["commit"]["id"] != history.main
        ):
            raise Hold("Forgejo merge or current main differs from the snapshot.")
        reviews = listing(client, path + "/reviews")
        merged = verify_reviews(pull, reviews, rules, report)
        if merged > now:
            raise Hold("Merge time is in the future.")
        pending = [
            sha
            for sha in (source.head, source.merge)
            if not checked(
                listing(client, f"{root}/commits/{sha}/statuses"), sha, rules
            )
        ]
        if pending:
            reason = "Missing or pending campo/check on " + ", ".join(pending)
            if now - merged >= rules.wait:
                raise Hold(reason)
            return Evidence(wait=reason, later_merges=later)
        return Evidence(later_merges=later)
    except Hold as error:
        return Evidence(hold=str(error))
    except ClientError:
        return Evidence(hold="Forgejo request failed.")
    except (
        ValueError,
        TypeError,
        KeyError,
        IndexError,
        AttributeError,
        RuntimeError,
        OSError,
        OverflowError,
    ):
        return Evidence(hold="Invalid or incomplete Git or Forgejo evidence.")
