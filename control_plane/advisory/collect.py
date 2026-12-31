"""Live sandbox and host collector: assemble scorecard bundles from Paperclip and Git.

Reads a running Campo deployment's Paperclip issues, heartbeat runs, and agents plus the
matching Git host pull requests, reviews, and commit statuses, then emits the exact
bundle list that `control_plane.advisory.scorecard.aggregate` consumes. Every network
read goes through an injected callable, so unit tests supply fakes and never open a
socket. Tokens come from the environment or a file and are never logged.
"""

import argparse
import json
import os
import re
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from control_plane.advisory import paperclip_evidence, pull_links, scores
from control_plane.advisory.readers import (
    THROUGHPUT_STATES,
    LiveSettings,
    Readers,
    SharedAccountReaders,
    live_readers,
    with_check_name,
)
from control_plane.advisory.scorecard import aggregate, render_table
from control_plane.advisory.trace import _moment
from control_plane.delivery import states

__all__ = [
    "PAGE_LIMIT",
    "LiveSettings",
    "Readers",
    "collect_bundles",
    "live_readers",
    "main",
    "read_token",
    "with_check_name",
]

Row = dict[str, Any]
# The operator points the collector at one repository, so every linked pull
# request is read from it. A bundle with no pull request still contributes its
# runs; only finalized deliveries need Forgejo evidence.
DEFAULT_REPO = "campo-team/campo"
# A sandbox can hold 500+ issues, and an unfiltered `/issues` read on one times
# out. The collector therefore always pages with an explicit status filter and a
# hard page cap: each page asks for PAGE_LIMIT rows and MAX_PAGES bounds the walk
# so a misbehaving server fails loudly instead of looping. Retest against a 500+
# issue sandbox before raising either bound.
PAGE_LIMIT = 100
MAX_PAGES = 100
# Paperclip stamps runs, comments and issues in RFC 3339 with a trailing Z.
_RFC3339 = re.compile(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?Z$")


def _rfc3339(value: Any) -> str | None:
    """Normalize a Paperclip timestamp to the RFC 3339 Z form the schema wants."""
    return value if isinstance(value, str) and _RFC3339.match(value) else None


def _paginate(
    fetch: Callable[[int, int], Any], limit: int, max_pages: int
) -> list[Row]:
    """Walk `fetch(page, limit)` until a short or empty page, bounded by max_pages."""
    items: list[Row] = []
    for page in range(1, max_pages + 1):
        batch = fetch(page, limit)
        if not isinstance(batch, list):
            raise ValueError("page response must be a list")
        items.extend(row for row in batch if isinstance(row, dict))
        if len(batch) < limit:
            return items
    raise ValueError("page cap exceeded before the collection ended")


def _agents_by_id(agents: list[Any]) -> Row:
    """Map agent id to the metadata the scorecard reads (identity, role, model)."""
    result: Row = {}
    for agent in agents:
        if not isinstance(agent, dict):
            raise ValueError("agent must be an object")
        identifier = agent.get("id")
        if not isinstance(identifier, str):
            raise ValueError("agent needs a string id")
        result[identifier] = paperclip_evidence.labels(agent)
    return result


def _run(raw: Row) -> Row:
    """Project a Paperclip heartbeat run onto the fields the scorecard reads."""
    usage = raw.get("usageJson")
    projected: Row = {
        "id": raw.get("id"),
        "agentId": raw.get("agentId"),
        "status": raw.get("status"),
        "errorCode": raw.get("errorCode"),
        "timedOut": raw.get("timedOut"),
        "usageJson": usage if isinstance(usage, dict) else {},
    }
    for key in (
        "costUsd",
        "costStatus",
        "createdAt",
        "startedAt",
        "finishedAt",
        "retryOfRunId",
        "wakeReason",
        "setupProbe",
    ):
        if key in raw:
            projected[key] = raw[key]
    context = raw.get("contextSnapshot")
    # Fall back to contextSnapshot only when top-level wakeReason is absent or empty,
    # so a nullable top-level wakeReason never wipes out setup_probe / monitor_due.
    if (
        not projected.get("wakeReason")
        and isinstance(context, dict)
        and context.get("wakeReason")
    ):
        projected["wakeReason"] = context["wakeReason"]
    if isinstance(raw.get("monitorChanged"), bool):
        projected["monitorChanged"] = raw["monitorChanged"]
    elif isinstance(context, dict) and isinstance(context.get("changed"), bool):
        projected["monitorChanged"] = context["changed"]
    mode = paperclip_evidence.billing_mode(raw)
    if mode:
        projected["billingMode"] = mode
    for key in ("inputTokens", "outputTokens", "cachedInputTokens"):
        if raw.get(key) is not None:
            projected[key] = raw[key]
    return projected


def _comments_by_issue(
    fetch: Callable[[str, int, int], Any],
    issue_ids: list[str],
    limit: int,
    max_pages: int,
) -> dict[str, list[Row]]:
    grouped: dict[str, list[Row]] = {}
    for identifier in issue_ids:

        def fetch_page(page: int, size: int, i: str = identifier) -> Any:
            return fetch(i, page, size)

        grouped[identifier] = _paginate(fetch_page, limit, max_pages)
    return grouped


def _run_issue_id(raw: Row) -> str | None:
    """Resolve the issue id from top-level, contextSnapshot, or usageJson.ledgerScope."""
    direct = raw.get("issueId")
    if isinstance(direct, str) and direct:
        return direct
    snapshot = raw.get("contextSnapshot")
    if isinstance(snapshot, dict):
        snap_id = snapshot.get("issueId")
        if isinstance(snap_id, str) and snap_id:
            return snap_id
    usage = raw.get("usageJson")
    scope = usage.get("ledgerScope") if isinstance(usage, dict) else None
    if isinstance(scope, dict):
        scope_id = scope.get("issueId")
        if isinstance(scope_id, str) and scope_id:
            return scope_id
    return None


def _runs_by_issue(
    fetch: Callable[[int, int], Any], issue_ids: list[str], limit: int, max_pages: int
) -> dict[str, list[Row]]:
    """Group the bounded run collection by issue id on the client side.

    Paperclip's heartbeat-runs list ignores the issueId filter and page/offset on
    some deployments and repeats the first page, so the collector reads the run
    collection once (bounded by the page cap) and groups it here. A run with no
    issueId, or one outside the collected issues, is dropped. Retest against a
    sandbox whose runs endpoint honors issueId before trusting a per-issue read.
    """
    wanted = set(issue_ids)
    grouped: dict[str, list[Row]] = {identifier: [] for identifier in issue_ids}
    seen_runs: set[str] = set()
    for raw in _paginate(fetch, limit, max_pages):
        run_id = raw.get("id")
        if isinstance(run_id, str):
            if run_id in seen_runs:
                continue
            seen_runs.add(run_id)
        identifier = _run_issue_id(raw)
        if identifier in wanted:
            grouped[identifier].append(_run(raw))
    return grouped


def _status_rows(combined: Any) -> list[Row]:
    """Flatten a combined-status body into per-context rows with `at`."""
    if not isinstance(combined, dict):
        return []
    return [
        {
            "context": entry.get("context"),
            "state": entry.get("status"),
            "at": entry.get("created_at"),
        }
        for entry in combined.get("statuses") or []
        if isinstance(entry, dict)
    ]


def _credit(pull: Row, author: str | None) -> Row:
    """Name the agent as the author; agents often share one account on GitHub."""
    login = paperclip_evidence.account(author)
    if login is None:
        return pull
    return pull | {"user": {"login": login}, "git_user": pull.get("user")}


def _unique(rows: list[Row]) -> list[Row]:
    """Drop repeats: a task that changes status mid-read shows up in both lists."""
    return list({row.get("id"): row for row in rows}.values())


def _bundle(
    issue: Row,
    children: Row,
    agents: Row,
    readers: Readers,
    link: tuple[int, str | None] | None,
) -> Row:
    runs, comments = children["runs"], children["comments"]
    team = issue.get("teamId") or issue.get("projectId")
    bundle: Row = {
        "issue": {
            **({"teamId": team} if team else {}),
            "identifier": issue.get("identifier"),
            "title": issue.get("title"),
            "status": issue.get("status"),
            "startedAt": _rfc3339(issue.get("startedAt")),
            "completedAt": _rfc3339(issue.get("completedAt")),
        },
        "agents": agents,
        "runs": runs,
        "comments": comments,
    }
    if link is None:
        return bundle  # runs-only issue: no pull request of its own
    number, author = link
    pull = readers.get_pull(number)
    if not isinstance(pull, dict):
        raise ValueError("pull response must be an object")
    reviews = _paginate(
        lambda page, size: readers.list_reviews(number, page, size),
        children["limit"],
        children["max_pages"],
    )
    if isinstance(readers, SharedAccountReaders):
        pull = _credit(pull, author)
        activity = readers.list_activity(issue["id"])
        reviews += paperclip_evidence.decisions(activity)
        polls = paperclip_evidence.monitor_polls(activity)
        if polls:
            bundle["monitorPolls"] = polls
        if author in agents:
            model = agents[author]["campoModel"]
            model = paperclip_evidence.used_model(runs, author, model)
            bundle["agents"] = agents | {author: agents[author] | {"campoModel": model}}
    head = (pull.get("head") or {}).get("sha")
    base = pull.get("merge_base") or (pull.get("base") or {}).get("sha")
    labels = [
        label.get("name")
        for label in pull.get("labels") or []
        if isinstance(label, dict)
    ]
    bundle |= {
        "pull": pull,
        "reviews": reviews,
        "labels": labels,
        "statuses": {
            "head": _status_rows(
                readers.get_status(head) if isinstance(head, str) else None
            ),
            "merge_base": _status_rows(
                readers.get_status(base) if isinstance(base, str) else None
            ),
        },
    }
    return bundle


def collect_bundles(
    readers: Readers,
    *,
    limit: int = PAGE_LIMIT,
    max_pages: int = MAX_PAGES,
    runs_only: bool = False,
) -> list[Row]:
    """Assemble scorecard bundles from injected Paperclip and Git host readers.

    `readers.list_issues(page, limit)` and `list_agents(page, limit)` page Paperclip
    collections; the caller filters issues to a bounded status set. `list_runs` and
    `list_comments` page one issue's children by id. `get_pull(number)`,
    `list_reviews(number, page, limit)` and `get_status(sha)` read the Git host.
    """
    issues = [
        issue
        for issue in _unique(_paginate(readers.list_issues, limit, max_pages))
        if isinstance(issue.get("id"), str)
    ]
    agents = _agents_by_id(_paginate(readers.list_agents, limit, max_pages))
    issue_ids = [issue["id"] for issue in issues]
    runs = _runs_by_issue(readers.list_runs, issue_ids, limit, max_pages)
    # Keep pull ownership and scores on the original task set. Other tasks
    # need only their runs, not a separate read for every comment and pull.
    extra = [i for i in issues if runs_only or i.get("status") in THROUGHPUT_STATES]
    extra_ids = {i["id"] for i in extra}
    issue_ids = [key for key in issue_ids if key not in extra_ids]
    comments = _comments_by_issue(readers.list_comments, issue_ids, limit, max_pages)
    children = {
        identifier: {
            "runs": runs[identifier],
            "comments": comments[identifier],
            "limit": limit,
            "max_pages": max_pages,
        }
        for identifier in issue_ids
    }
    shared = readers if isinstance(readers, SharedAccountReaders) else None
    links = [
        link
        for identifier in issue_ids
        for link in pull_links.links(
            identifier,
            children[identifier],
            shared.list_products(identifier) if shared else [],
            shared.repo if shared else "",
        )
    ]
    owners = pull_links.owners(links)
    bundles = [
        _bundle(issue, children[issue["id"]], agents, readers, owners.get(issue["id"]))
        for issue in issues
        if issue["id"] not in extra_ids
    ] + [
        _bundle(
            issue, {"runs": runs[issue["id"]], "comments": []}, agents, readers, None
        )
        | {"throughputOnly": True}
        for issue in extra
        if runs[issue["id"]] or readers.run_coverage
    ]
    for bundle in bundles:
        bundle.update(readers.run_coverage)
    return bundles


def read_token(env_var: str, token_file: Path | None) -> str:
    """Resolve a token from a file (preferred) or an environment variable.

    Raises ValueError naming the variable but never its value when neither source
    is set, so a missing credential cannot leak into logs.
    """
    if token_file is not None:
        return token_file.read_text(encoding="utf-8").strip()
    token = os.environ.get(env_var)
    if not token:
        raise ValueError(f"missing credential: set {env_var} or pass a token file")
    return token


def _live_parser() -> argparse.ArgumentParser:
    from control_plane.git_provider import supported_providers

    parser = argparse.ArgumentParser(
        prog="campo advisory collect",
        description="Collect scorecard bundles from a live sandbox or host.",
    )
    parser.add_argument("--paperclip-url", required=True)
    parser.add_argument(
        "--git-provider", choices=supported_providers(), default="forgejo"
    )
    parser.add_argument("--git-url", help="Git host API origin")
    parser.add_argument("--company-id", required=True)
    parser.add_argument("--repository", default=DEFAULT_REPO)
    parser.add_argument(
        "--check-name",
        default=states.CHECK,
        help="Name of the project's own check on the Git host (default: %(default)s)",
    )
    parser.add_argument("--paperclip-token-file", type=Path)
    parser.add_argument(
        "--git-token-file",
        type=Path,
        help="0600 file containing the Git host token",
    )
    parser.add_argument("--format", choices=("text", "json"), default="text")
    # One missing pull request (404) stops a full export. Keep run collection
    # available, but scores would be misleading without pull requests and reviews.
    # Before changing this, retest a missing pull request and score publication.
    parser.add_argument(
        "--runs-only",
        action="store_true",
        help="Save only activity for team telemetry. Skip comments, Git reads and scores.",
    )
    parser.add_argument("--out", type=Path, help="Save the collected JSON bundles")
    parser.add_argument(
        "--publish-scores",
        type=Path,
        help="Refresh score-snapshot.json atomically in DIR",
    )
    parser.add_argument("--as-of", help="Snapshot timestamp with UTC offset")
    return parser


def _publish_scores(directory: Path, bundles: list[Row], as_of: datetime) -> None:
    stamp = as_of.astimezone(UTC).isoformat().replace("+00:00", "Z")
    # `_paginate` raises on `MAX_PAGES`, so reaching this helper guarantees every
    # Paperclip/Git page finished. Drop runs-only tasks without a pull request
    # because Wilson routing scores finalized pull-request deliveries only.
    pull_bundles = [b for b in bundles if isinstance(b.get("pull"), dict)]
    evaluated = scores.evaluate(
        {"complete": True, "as_of": stamp, "bundles": pull_bundles}
    )
    scores.publish(directory, evaluated, as_of)


def _git_url(parser: argparse.ArgumentParser, args: argparse.Namespace) -> str:
    from control_plane.git_provider import GITHUB_DEFAULT_ORIGIN

    if args.runs_only and (not args.out or args.publish_scores):
        parser.error("--runs-only requires --out and cannot publish scores")
    git_url = args.git_url or (
        GITHUB_DEFAULT_ORIGIN if args.git_provider == "github" else ""
    )
    if not git_url:
        parser.exit(2, "campo advisory collect: --git-url is required\n")
    return git_url


def main(argv: list[str] | None = None) -> None:
    """CLI: read a live sandbox or host and print or save the scorecard.

    Tokens come from `PAPERCLIP_API_KEY` and `CAMPO_GIT_TOKEN` (falling back to
    `CAMPO_FORGEJO_TOKEN` or `GITHUB_TOKEN`) or the token-file flags and are never
    printed.
    """
    from control_plane.git_provider import resolve_token

    parser = _live_parser()
    args = parser.parse_args(argv)
    git_url = _git_url(parser, args)
    try:
        paperclip_token = read_token("PAPERCLIP_API_KEY", args.paperclip_token_file)
        git_token = resolve_token(args.git_provider, token_file=args.git_token_file)
    except ValueError as error:
        parser.exit(2, f"campo advisory collect: {error}\n")
    except OSError:
        parser.exit(1, "campo advisory collect: credential_unavailable\n")
    try:
        settings = LiveSettings(
            args.paperclip_url,
            paperclip_token,
            args.company_id,
            args.repository,
            git_url,
            git_token,
            git_provider=args.git_provider,
        )
        bundles = collect_bundles(
            with_check_name(live_readers(settings), args.check_name),
            runs_only=args.runs_only,
        )
    except ValueError as error:
        parser.exit(2, f"campo advisory collect: {error}\n")
    except (OSError, RuntimeError) as error:
        parser.exit(1, f"campo advisory collect: collection_failed: {error}\n")
    if args.out is not None:
        args.out.write_text(
            json.dumps(bundles, indent=2, sort_keys=True, allow_nan=False) + "\n",
            encoding="utf-8",
        )
    if args.runs_only:
        return
    as_of = _moment(args.as_of) if args.as_of else datetime.now(UTC)
    if as_of is None:
        parser.exit(2, "campo advisory collect: invalid --as-of\n")
    if args.publish_scores is not None:
        _publish_scores(args.publish_scores, bundles, as_of)
    scorecard = aggregate(bundles, as_of=as_of)
    print(
        json.dumps(scorecard, indent=2, sort_keys=True, allow_nan=False)
        if args.format == "json"
        else render_table(scorecard)
    )


if __name__ == "__main__":  # pragma: no cover
    main()
