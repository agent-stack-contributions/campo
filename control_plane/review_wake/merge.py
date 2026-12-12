"""Land an approved pull request as `campo-merge`, only when every gate holds.

CAM-79 (P0.1b). `eligible` is a pure function of the facts Forgejo hands over, so
every rule has a table test. `run` is the only part that talks HTTP, and it reads
and merges through one `ForgejoClient` that holds `campo-merge`'s own token.

A pull request merges only when, on its exact current head:

* the base is `main`, it is not a draft, it is mergeable, it comes from the same
  repository, its author is not `campo-merge`, and it is not an owner's
  `campo-sync/` pull request (`campo sandbox repo sync` lands those itself, as a
  fast-forward);
* an APPROVED review of that head exists from an account that is not the author,
  not `campo-merge` and not the author's own Paperclip agent (`pc-<uuid>` logins
  map to agents, so two logins of one agent are one voice);
* `campo/check` is `success` on that head, no verdict on it asks for changes, and
  no official review request is still open;
* no changed file, old or new path of a rename, matches an owner-gated glob.

The merge call carries `head_commit_id`, so Forgejo refuses it when the head moved
between this check and the merge.

Pause state is a Paperclip issue, never a local flag. Every run first reads the
head of `main`: a `failure` or `error` on its `campo/check` (or none at all after
`main_check_timeout`) opens the issue keyed `main-red@<sha>`, assigned to the lead.
While any such issue is open no pull request merges. When `main` is green the same
run closes it. Setting `delivery.autonomous_merge: false` removes the timer.
"""

import argparse
import fnmatch
import json
import os
import re
import sys
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

from control_plane.clients.forgejo import ForgejoClient, paginate
from control_plane.clients.http import ClientError
from control_plane.review_wake import board, states
from control_plane.review_wake.auth import paperclip_from_env

Call = Callable[..., Any]
LIMIT = 100

# The Forgejo account that lands pull requests. It never approves.
MERGER = "campo-merge"
BRANCH = "main"
# ADR-001 decision 2: only the owner may land a change to these paths.
OWNER_GATED = (
    ".forgejo/**",
    "config/catalog/**",
    "qualification/quality/**",
    "mise.toml",
    "pyproject.toml",
    "deploy/**",
)
# Minutes a head of `main` may go without a `campo/check` before merging pauses.
MAIN_CHECK_TIMEOUT = 30.0
PAUSE_PREFIX = "main-red@"
# `campo sandbox repo sync` proposes `campo-sync/<sha>` and lands it itself with a
# fast-forward (`sandbox.forge.advance`). A merge commit here would break that sync.
SYNC_PREFIX = "campo-sync/"


def glob_regex(glob: str) -> str:
    """The anchored regular expression Forgejo's CODEOWNERS reads for one glob.

    Forgejo matches CODEOWNERS patterns as regular expressions, not gitignore
    globs, so `docs/**` has to be written `^docs/.*`.
    """
    if glob.endswith("/**"):
        return "^" + re.escape(glob[:-3]) + "/.*"
    return "^" + re.escape(glob) + "$"


def gated(path: str, globs: tuple[str, ...] = OWNER_GATED) -> bool:
    """Whether a repository path is owner-gated. `dir/**` covers everything below."""
    clean = path.lstrip("/")
    for glob in globs:
        if glob.endswith("/**"):
            if clean.startswith(glob[:-2]):
                return True
        elif fnmatch.fnmatchcase(clean, glob):
            return True
    return False


def touched(
    files: list[dict[str, Any]], globs: tuple[str, ...] = OWNER_GATED
) -> list[str]:
    """The owner-gated paths a pull request changes: new and old path of a rename."""
    found: list[str] = []
    for row in files:
        for name in (row.get("filename"), row.get("previous_filename")):
            if name and gated(str(name), globs) and str(name) not in found:
                found.append(str(name))
    return found


def owner_gated_from(path: str) -> tuple[str, ...]:
    """The operator's owner-gated globs, read from the sandbox's mode-600 file.

    `delivery.owner_gated` names the paths only the owner may merge, so a project
    can gate its own lock file. The list can be long and `_argument` rejects `*`,
    so it arrives as JSON rather than on the command line. A missing or malformed
    file is an error: silently falling back to Campo's own list would stop gating
    the project's dependency lock. `.forgejo/**` is always gated, whatever the
    file says, because it holds the workflow that chooses the check command.
    """
    globs = json.loads(Path(path).read_text())
    if not isinstance(globs, list) or not all(
        isinstance(glob, str) and glob for glob in globs
    ):
        raise ValueError(f"{path} must be a JSON list of path globs")
    if OWNER_GATED[0] not in globs:
        return (OWNER_GATED[0], *globs)
    return tuple(globs)


@dataclass(frozen=True)
class Decision:
    """Whether one head may land, and the first rule that says no."""

    ok: bool
    reason: str = ""


def _login(row: dict[str, Any]) -> str:
    return str((row.get("user") or {}).get("login") or "")


def _verdicts(reviews: list[dict[str, Any]], head: str) -> list[dict[str, Any]]:
    """Reviews that record a live verdict on exactly this head, any author."""
    return [
        row
        for row in reviews
        if row.get("state") in states.VERDICTS
        and not row.get("dismissed")
        and not row.get("stale")
        and row.get("commit_id") == head
    ]


def _shape(pull: dict[str, Any], repository: str, merger: str, branch: str) -> str:
    """Why the pull request itself, apart from its reviews, may not land; else ''."""
    author = states.author(pull)
    source = ((pull.get("head") or {}).get("repo") or {}).get("full_name")
    if not states.head_of(pull):
        return "the pull request has no head commit"
    if pull.get("draft"):
        return "a draft pull request does not merge"
    if (pull.get("base") or {}).get("ref") != branch:
        return f"the base is not {branch}"
    if not source or source != repository:
        return "the head is not in this repository (fork)"
    if author == merger:
        return f"{merger} authored this pull request"
    if str((pull.get("head") or {}).get("ref") or "").startswith(SYNC_PREFIX):
        return "the owner lands sync pull requests"
    if pull.get("mergeable") is not True:
        return "the pull request is not mergeable"
    return ""


def _judged(
    pull: dict[str, Any],
    reviews: list[dict[str, Any]],
    merger: str,
    *,
    owner_pending: bool,
) -> str:
    """Why the reviews on the head do not allow a merge; else ''."""
    head, author = states.head_of(pull), states.author(pull)
    verdicts = _verdicts(reviews, head)
    if any(row.get("state") == "REQUEST_CHANGES" for row in verdicts):
        return "a live review asks for changes"
    # Forgejo 15 keeps a reviewer in `requested_reviewers` even after they post
    # an APPROVED review on the head; only unfulfilled requests block merging.
    approved_logins = {
        _login(row) for row in verdicts if row.get("state") == "APPROVED"
    }
    pending_reviewers = [
        row
        for row in (pull.get("requested_reviewers") or [])
        if str(row.get("login") or "") not in approved_logins
        and not (owner_pending and row.get("login") == "owner")
    ]
    if pending_reviewers or pull.get("requested_reviewers_teams"):
        return "an official review request is still open"
    # Sandbox autonomous-merge policy (docs/forgejo-delivery.md): non-owner-gated
    # PRs on the sandbox Forgejo intentionally land on one independent peer
    # approval plus green `campo/check`; owner-gated paths additionally require
    # `@owner` via `.forgejo/CODEOWNERS` + `block_on_official_review_requests`.
    # Public GitHub keeps its own separate maintainer + automated-reviewer gate.
    for row in verdicts:
        if row.get("state") == "APPROVED" and states.independent(
            _login(row), author, merger
        ):
            return ""
    return f"no independent approval stands on {head}"


@dataclass(frozen=True)
class Facts:
    """What Forgejo says about one pull request head."""

    pull: dict[str, Any]
    reviews: list[dict[str, Any]]
    statuses: list[dict[str, Any]]
    files: list[dict[str, Any]]
    owner_globs: tuple[str, ...] = OWNER_GATED


def ready(
    facts: Facts,
    *,
    repository: str,
    merger: str = MERGER,
    branch: str = BRANCH,
    for_export: bool = False,
) -> Decision:
    """Judge one head. Export leaves the sandbox CODEOWNERS review to the owner."""
    pull, head = facts.pull, states.head_of(facts.pull)
    owned = touched(facts.files, facts.owner_globs)
    why = _shape(pull, repository, merger, branch) or _judged(
        pull, facts.reviews, merger, owner_pending=for_export and bool(owned)
    )
    if why:
        return Decision(False, why)
    if states.check(facts.statuses, head) != "success":
        return Decision(False, f"{states.CHECK} is not success on {head}")
    if owned and not for_export:
        return Decision(False, "owner-gated paths: " + ", ".join(owned))
    return Decision(True, f"approved and green at {head}")


def eligible(
    facts: Facts,
    *,
    repository: str,
    enabled: bool,
    merger: str = MERGER,
    branch: str = BRANCH,
) -> Decision:
    """Keep the merge kill switch outside the shared readiness rules."""
    if not enabled:
        return Decision(False, "delivery.autonomous_merge is off")
    return ready(facts, repository=repository, merger=merger, branch=branch)


def main_state(
    statuses: list[dict[str, Any]],
    head: str,
    committed: datetime | None,
    now: datetime,
    timeout: float = MAIN_CHECK_TIMEOUT,
) -> str:
    """`green`, `red`, `pending`, or `missing` once the check is overdue."""
    value = states.check(statuses, head)
    if value == "success":
        return "green"
    if value in states.CHECK_BAD:
        return "red"
    if not value and committed is not None:
        if (now - committed).total_seconds() / 60.0 >= timeout:
            return "missing"
    return "pending"


def _is_pause(row: dict[str, Any], head: str = "") -> bool:
    """Whether a Paperclip issue is a red-main pause (for any head, or one head).

    Real Paperclip does not persist `idempotencyKey` on issue rows, so the
    reconciler stamps `campo:main-red@<head>` in the description and checks
    both fields.
    """
    key = f"{PAUSE_PREFIX}{head}"
    marker = f"campo:{key}"
    idem = str(row.get("idempotencyKey") or "")
    desc = str(row.get("description") or "")
    if head:
        return idem == key or marker in desc
    return idem.startswith(PAUSE_PREFIX) or f"campo:{PAUSE_PREFIX}" in desc


def open_pauses(paperclip: Call, company: str, project: str) -> list[dict[str, Any]]:
    """Every open `main-red@` issue of the project: merging is paused while one exists."""
    path = f"/api/companies/{company}/issues?" + urlencode(
        {"projectId": project, "limit": LIMIT}
    )
    return [
        row
        for row in paperclip(path) or []
        if _is_pause(row) and row.get("status") not in states.DONE
    ]


@dataclass(frozen=True)
class Conf:
    """Where `campo-merge` works and whom it tells."""

    slug: str
    company_id: str
    project_id: str
    lead: str
    enabled: bool = True
    timeout: float = MAIN_CHECK_TIMEOUT
    # Paths only the owner may merge. Defaults to Campo's own list, which is what
    # every sandbox without `delivery.owner_gated` keeps.
    owner_gated: tuple[str, ...] = OWNER_GATED


def pause(paperclip: Call, conf: Conf, head: str, why: str) -> None:
    """Open the fix-or-revert issue for a red head of `main`, once per head."""
    for existing in open_pauses(paperclip, conf.company_id, conf.project_id):
        if _is_pause(existing, head):
            return
    issue = paperclip(
        f"/api/companies/{conf.company_id}/issues",
        {
            "title": f"main is red at {head[:12]}: fix or revert",
            "description": (
                f"`{states.CHECK}` is {why} on `{BRANCH}` at `{head}`. Merging by "
                f"`{MERGER}` is paused until `{BRANCH}` is green again: land a fix "
                "or revert. The delivery reconciler closes this issue itself when "
                f"`{states.CHECK}` is green on the head of `{BRANCH}`.\n\n"
                f"<!-- campo:{PAUSE_PREFIX}{head} -->"
            ),
            "projectId": conf.project_id,
            "assigneeAgentId": conf.lead,
            "status": "todo",
            "idempotencyKey": f"{PAUSE_PREFIX}{head}",
        },
    )
    if issue.get("status") in states.DONE:
        paperclip(f"/api/issues/{issue['id']}", {"status": "todo"}, "PATCH")


def _moment(text: str) -> datetime | None:
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None


def guard_main(forge: ForgejoClient, paperclip: Call, conf: Conf, now: datetime) -> str:
    """Pause or resume from the head of `main`; return why merging is paused, or ''."""
    commit = forge.call(f"/repos/{conf.slug}/branches/{BRANCH}").get("commit") or {}
    head = str(commit.get("id") or "")
    if not head:
        raise RuntimeError(f"{BRANCH} has no head commit")
    checks = paginate(forge, f"/repos/{conf.slug}/commits/{head}/statuses")
    where = main_state(
        checks, head, _moment(str(commit.get("timestamp") or "")), now, conf.timeout
    )
    if where in ("red", "missing"):
        pause(paperclip, conf, head, where)
        return f"paused: {states.CHECK} is {where} on {BRANCH} at {head}"
    rows = open_pauses(paperclip, conf.company_id, conf.project_id)
    if where == "green":
        for row in rows:
            paperclip(f"/api/issues/{row['id']}", {"status": "done"}, "PATCH")
        return ""
    return f"paused: {BRANCH} at {head} is not green yet" if rows else ""


def land(forge: ForgejoClient, conf: Conf, pull: dict[str, Any]) -> tuple[str, str]:
    """Evaluate one pull request and merge it on its evaluated head, or say why not."""
    base = f"/repos/{conf.slug}/pulls/{pull['number']}"
    # The list view's `mergeable` can be stale: judge the pull request itself.
    fresh = forge.call(base)
    head = states.head_of(fresh)
    facts = Facts(
        fresh,
        paginate(forge, f"{base}/reviews"),
        paginate(forge, f"/repos/{conf.slug}/commits/{head}/statuses"),
        paginate(forge, f"{base}/files"),
        owner_globs=conf.owner_gated,
    )
    verdict = eligible(facts, repository=conf.slug, enabled=conf.enabled)
    if not verdict.ok:
        return head, f"held: {verdict.reason}"
    response = forge.request(
        "POST", f"{base}/merge", {"Do": "merge", "head_commit_id": head}
    )
    if not 200 <= response.status < 300:
        return head, f"refused: HTTP {response.status}"
    return head, f"merged at {head}"


def run(
    forge: ForgejoClient, paperclip: Call, conf: Conf, now: datetime | None = None
) -> dict[str, str]:
    """One pass: guard `main`, then merge at most one eligible pull request."""
    if not conf.enabled:
        return {"autonomous_merge": "off"}
    paused = guard_main(forge, paperclip, conf, now or datetime.now(UTC))
    if paused:
        return {"autonomous_merge": paused}
    done: dict[str, str] = {}
    for pull in paginate(forge, f"/repos/{conf.slug}/pulls?state=open"):
        key = f"PR-{pull['number']}@{states.head_of(pull)}"
        try:
            head, result = land(forge, conf, pull)
        except (ClientError, RuntimeError, OSError, ValueError) as error:
            done[key] = f"failed: {error}"
            continue
        key = board.key(pull["number"], head)
        done[key] = result
        try:
            board.report_merge(paperclip, conf, pull, head, result)
        except (RuntimeError, OSError, ValueError) as error:
            done[f"{key}:tracker"] = f"failed: {error}"
        if result.startswith("merged"):
            # One landing per pass: the next pull request is judged against the
            # new `main`, and a bad merge stops at one.
            break
    return done


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--forgejo", required=True, help="Forgejo origin")
    parser.add_argument("--repository", required=True, help="owner/repo")
    parser.add_argument("--company", required=True)
    parser.add_argument("--project", required=True)
    parser.add_argument("--lead", required=True, help="agent told when main is red")
    parser.add_argument("--main-check-timeout", type=float, default=MAIN_CHECK_TIMEOUT)
    parser.add_argument(
        "--owner-gated",
        default=None,
        help="JSON file listing the globs only the owner may merge",
    )
    args = parser.parse_args()
    conf = Conf(
        args.repository,
        args.company,
        args.project,
        args.lead,
        timeout=args.main_check_timeout,
        owner_gated=(
            owner_gated_from(args.owner_gated) if args.owner_gated else OWNER_GATED
        ),
    )
    # Tokens come from the environment so they never appear in a command line.
    forge = ForgejoClient(args.forgejo, os.environ["CAMPO_MERGE_TOKEN"])
    paperclip = paperclip_from_env()
    result = run(forge, paperclip, conf)
    json.dump(result, sys.stdout, indent=2)
    sys.stdout.write("\n")
    if any(value.startswith("failed") for value in result.values()):
        sys.exit(1)


if __name__ == "__main__":
    main()
