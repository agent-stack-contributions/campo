"""Land at most one independently approved, green pull request per pass.

`eligible` checks the current head against the rules in docs/forgejo-delivery.md.
`run` records a failed or overdue main check in Paperclip until main turns green.
Only a reviewer can identify a fix for a failed check. Forgejo enforces the
reviewed head through `head_commit_id` on the merge request.
"""

import argparse
import json
import os
import sys
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from control_plane.clients.forgejo import ForgejoClient, paginate
from control_plane.clients.http import ClientError
from control_plane.clients.paperclip import Call, paperclip_from_env
from control_plane.delivery import board, heads, hold, scratch, states
from control_plane.delivery.policy import OWNER_GATED as OWNER_GATED
from control_plane.delivery.policy import gated as gated
from control_plane.delivery.policy import glob_regex as glob_regex
from control_plane.delivery.policy import owner_gated_from as owner_gated_from
from control_plane.delivery.policy import touched as touched

# The Forgejo account that lands pull requests. It never approves.
MERGER = "campo-merge"
BRANCH = "main"
# Minutes a head of `main` may go without a `campo/check` before merging pauses.
MAIN_CHECK_TIMEOUT = 30.0
PAUSE_PREFIX = "main-red@"
# `campo sandbox repo sync` proposes `campo-sync/<sha>` and lands it itself with a
# fast-forward (`sandbox.forge.advance`). A merge commit here would break that sync.
SYNC_PREFIX = "campo-sync/"


@dataclass(frozen=True)
class Decision:
    """Whether one head may land, and the first rule that says no."""

    ok: bool
    reason: str = ""


def _login(row: dict[str, Any]) -> str:
    return str((row.get("user") or {}).get("login") or "")


def _verdicts(reviews: list[dict[str, Any]], head: str) -> list[dict[str, Any]]:
    """Latest live verdict per reviewer on this head (CAM-603).

    Forgejo 15 leaves a reviewer's earlier `REQUEST_CHANGES` row undismissed
    even after the same reviewer submits `APPROVED` on the same commit, so
    delivery collapses per reviewer by `states.verdict_key`.
    """
    latest: dict[str, dict[str, Any]] = {}
    for row in reviews:
        if (
            row.get("state") not in states.VERDICTS
            or row.get("dismissed")
            or row.get("stale")
            or row.get("commit_id") != head
        ):
            continue
        who = _login(row)
        prev = latest.get(who)
        if prev is None or states.verdict_key(row) > states.verdict_key(prev):
            latest[who] = row
    return list(latest.values())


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
    inactive_reviewers: frozenset[str] | None = frozenset(),
) -> str:
    """Why the reviews on the head do not allow a merge; else ''."""
    if inactive_reviewers is None:
        return "cannot verify reviewer status in Paperclip"
    head, author = states.head_of(pull), states.author(pull)
    verdicts = _verdicts(reviews, head)
    if any(row.get("state") == "REQUEST_CHANGES" for row in verdicts):
        return "a live review asks for changes"
    # Forgejo 15 keeps a reviewer in `requested_reviewers` even after they post
    # an APPROVED review on the head; only unfulfilled requests block merging.
    # Require an active independent approval before waiving paused reviewers (CAM-601).
    approved_logins = {
        _login(row) for row in verdicts if row.get("state") == "APPROVED"
    }
    active_approvers = {
        login
        for login in approved_logins
        if login not in inactive_reviewers and states.independent(login, author, merger)
    }
    # Sandbox autonomous-merge policy (docs/forgejo-delivery.md): non-owner-gated
    # PRs on the sandbox Forgejo land on one active independent peer approval
    # plus green `campo/check`; owner-gated paths still require `@owner` via
    # `.forgejo/CODEOWNERS` + `block_on_official_review_requests`. Public GitHub
    # keeps its own separate maintainer + automated-reviewer gate.
    if not active_approvers:
        return f"no independent approval stands on {head}"
    pending_reviewers = [
        row
        for row in (pull.get("requested_reviewers") or [])
        if str(row.get("login") or "") not in approved_logins
        and str(row.get("login") or "") not in inactive_reviewers
        and not (owner_pending and row.get("login") == "owner")
    ]
    if pending_reviewers or pull.get("requested_reviewers_teams"):
        return "an official review request is still open"
    return ""


@dataclass(frozen=True)
class Facts:
    """What Forgejo says about one pull request head."""

    pull: dict[str, Any]
    reviews: list[dict[str, Any]]
    statuses: list[dict[str, Any]]
    files: list[dict[str, Any]]
    owner_globs: tuple[str, ...] = OWNER_GATED
    inactive_reviewers: frozenset[str] | None = frozenset()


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
        pull,
        facts.reviews,
        merger,
        owner_pending=for_export and bool(owned),
        inactive_reviewers=facts.inactive_reviewers,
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
    """Every open `main-red@` issue of the project."""
    # Search descriptions so unrelated issues do not count toward the page bound,
    # and sort by id so offset pagination stays stable across concurrent updates.
    rows = board.list_issues(
        paperclip,
        company,
        {"projectId": project, "q": PAUSE_PREFIX, "sortField": "id", "sortDir": "asc"},
    )
    return [
        row for row in rows if _is_pause(row) and row.get("status") not in states.DONE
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
                "or revert. For a failed check, an independent reviewer can approve "
                f"a fix with exactly `campo:fix-main@{head}` as the review body. "
                "The timer closes this issue when "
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


def guard_main(
    forge: ForgejoClient, paperclip: Call, conf: Conf, now: datetime
) -> tuple[str, str]:
    """Return the pause reason and the only failing commit a reviewer may target."""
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
        reason = f"paused: {states.CHECK} is {where} on {BRANCH} at {head}"
        return reason, head if where == "red" else ""
    rows = open_pauses(paperclip, conf.company_id, conf.project_id)
    if where == "green":
        for row in rows:
            paperclip(f"/api/issues/{row['id']}", {"status": "done"}, "PATCH")
    elif rows:
        return f"paused: {BRANCH} at {head} is not green yet", ""
    return "", ""


def _approved_fix(facts: Facts, red_main: str) -> bool:
    """The same independent approval must name the failure, not just the PR."""
    author = states.author(facts.pull)
    if (
        not author
        or facts.inactive_reviewers is None
        or facts.pull.get("merge_base") != red_main
    ):
        return False
    return any(
        row.get("state") == "APPROVED"
        and str(row.get("body") or "").strip() == f"campo:fix-main@{red_main}"
        and _login(row) not in facts.inactive_reviewers
        and states.independent(_login(row), author, MERGER)
        for row in _verdicts(facts.reviews, states.head_of(facts.pull))
    )


def land(
    forge: ForgejoClient,
    conf: Conf,
    pull: dict[str, Any],
    *,
    red_main: str = "",
    inactive_reviewers: frozenset[str] | None = frozenset(),
) -> tuple[str, str]:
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
        inactive_reviewers=inactive_reviewers,
    )
    verdict = eligible(facts, repository=conf.slug, enabled=conf.enabled)
    if not verdict.ok:
        return head, f"held: {verdict.reason}"
    if red_main and not _approved_fix(facts, red_main):
        return head, f"held: not an approved fix for {red_main}"
    stale_requested = (
        [
            str(row.get("login") or "")
            for row in (fresh.get("requested_reviewers") or [])
            if str(row.get("login") or "") in inactive_reviewers
        ]
        if inactive_reviewers
        else []
    )
    if stale_requested:
        # Best-effort cleanup so Forgejo's branch protection stops holding a PR
        # on a paused or retired reviewer (CAM-601). DELETE may raise ClientError,
        # RuntimeError, OSError, or ValueError (for example 403/404/422 or a
        # transient transport failure). Falling through to POST /merge is safe
        # because Forgejo's `block_on_official_review_requests` still enforces
        # branch protection and refuses the merge if the request remains open.
        try:
            forge.request(
                "DELETE",
                f"{base}/requested_reviewers",
                {"reviewers": stale_requested},
            )
        except (ClientError, RuntimeError, OSError, ValueError):
            pass
    if red_main:
        # Forgejo pins the PR head but not the destination of a merge.
        current = forge.call(f"/repos/{conf.slug}/branches/{BRANCH}")
        if (current.get("commit") or {}).get("id") != red_main:
            return head, "held: main moved after the check"
    response = forge.request(
        "POST", f"{base}/merge", {"Do": "merge", "head_commit_id": head}
    )
    if not 200 <= response.status < 300:
        return head, f"refused: HTTP {response.status}"
    return head, f"merged at {head}"


def run(
    forge: ForgejoClient,
    paperclip: Call,
    conf: Conf,
    now: datetime | None = None,
    *,
    scratch_root: Path | None = None,
) -> dict[str, str]:
    """One pass: guard `main`, then merge at most one eligible pull request."""
    if not conf.enabled:
        return {"autonomous_merge": "off"}
    paused, red_main = guard_main(forge, paperclip, conf, now or datetime.now(UTC))
    if paused and not red_main:
        return {"autonomous_merge": paused}
    inactive = board.inactive_logins(paperclip, conf.company_id)
    done = {"autonomous_merge": paused} if paused else {}
    for pull in paginate(forge, f"/repos/{conf.slug}/pulls?state=open"):
        key = f"PR-{pull['number']}@{states.head_of(pull)}"
        try:
            head, result = land(
                forge, conf, pull, red_main=red_main, inactive_reviewers=inactive
            )
        except (ClientError, RuntimeError, OSError, ValueError) as error:
            done[key] = f"failed: {error}"
            continue
        key = heads.key(pull["number"], head)
        done[key] = result
        try:
            board.report_merge(paperclip, conf, pull, head, result)
        except (RuntimeError, OSError, ValueError) as error:
            done[f"{key}:tracker"] = f"failed: {error}"
        if result.startswith("merged") and scratch_root is not None:
            # The merge is already a fact; a failed sweep must not undo the
            # report, so it is recorded separately and never raises.
            try:
                done[f"{key}:scratch"] = scratch.report_sweep(
                    forge.call, conf.slug, pull["number"], scratch_root
                )
            except (RuntimeError, OSError, ValueError) as error:
                done[f"{key}:scratch"] = f"failed: {error}"
        if result.startswith("merged"):
            # One landing per pass: the next pull request is judged against the
            # new `main`, and a bad merge stops at one.
            break
    return done


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--git-url", required=True, help="Git host API origin")
    parser.add_argument("--repository", required=True, help="owner/repo")
    parser.add_argument("--company-id", required=True)
    parser.add_argument("--project-id", required=True)
    parser.add_argument("--lead", required=True, help="agent told when main is red")
    parser.add_argument("--main-check-timeout", type=float, default=MAIN_CHECK_TIMEOUT)
    # Opt-in only (no default): the sweep runs only after this merge, only
    # for this pull request, and a failure is recorded separately. A default
    # would sweep other pull requests' copies on every pass. Test:
    # test_merge_run_removes_only_the_merged_pull_requests_copy.
    parser.add_argument(
        "--scratch-root",
        default=None,
        help="scratch root whose pr-<number> copies are removed after a merge",
    )
    parser.add_argument(
        "--owner-gated",
        default=None,
        help="JSON file listing the globs only the owner may merge",
    )
    args = parser.parse_args()
    conf = Conf(
        args.repository,
        args.company_id,
        args.project_id,
        args.lead,
        timeout=args.main_check_timeout,
        owner_gated=(
            owner_gated_from(args.owner_gated) if args.owner_gated else OWNER_GATED
        ),
    )
    # Tokens come from the environment so they never appear in a command line.
    forge = ForgejoClient(args.git_url, os.environ["CAMPO_MERGE_TOKEN"])
    paperclip = paperclip_from_env()
    hold.exit_if_held(paperclip)
    result = run(
        forge,
        paperclip,
        conf,
        scratch_root=Path(args.scratch_root) if args.scratch_root else None,
    )
    json.dump(result, sys.stdout, indent=2)
    sys.stdout.write("\n")
    if any(value.startswith("failed") for value in result.values()):
        sys.exit(1)


if __name__ == "__main__":
    main()
