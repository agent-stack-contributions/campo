"""Read a live Paperclip server and Git host over HTTP for the scorecard.

`collect` assembles the evidence and does no I/O itself, so tests hand it fakes.
"""

import sys
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from typing import Any

from control_plane.delivery import states

# Paperclip returns the newest runs first and serves at most 1000 a page. The version
# Campo's sandbox pins has no `offset` for runs, so 1000 is also all it can return.
RUN_PAGE = 1000
THROUGHPUT_STATES = ("in_review", "blocked", "todo", "cancelled", "backlog")


@dataclass(frozen=True)
class Readers:
    """The injected callables that read one sandbox; fakes replace these in tests."""

    list_issues: Callable[[int, int], Any]
    list_agents: Callable[[int, int], Any]
    list_runs: Callable[[int, int], Any]
    list_comments: Callable[[str, int, int], Any]
    get_pull: Callable[[int], Any]
    list_reviews: Callable[[int, int, int], Any]
    get_status: Callable[[str], Any]

    @property
    def run_coverage(self) -> dict[str, Any]:
        return self.list_runs.coverage if isinstance(self.list_runs, _RunReader) else {}


@dataclass(frozen=True)
class SharedAccountReaders(Readers):
    """Readers for a Git host where agents share an account, as they do on GitHub.

    One task's linked results and activity in Paperclip name its author and reviewers.
    """

    list_products: Callable[[str], Any]
    list_activity: Callable[[str], Any]
    repo: str


def _fresh(rows: Any, seen: set[str]) -> list[Any]:
    """Return rows whose string id has not been seen yet (stops unpaged loops)."""
    if not isinstance(rows, list):
        return []
    fresh = []
    for row in rows:
        rid = row.get("id") if isinstance(row, dict) else None
        if isinstance(rid, str):
            if rid in seen:
                continue
            seen.add(rid)
        fresh.append(row)
    return fresh


def _issue_reader(call: Callable[..., Any], part: str) -> Callable[[str], Any]:
    # Paperclip returns a task's whole `work-products` and `activity` lists, without a
    # page or limit option. Checked in the version Campo pins (1b4c8038) and in
    # 2026.1221.0. If a server capped them, a busy task could lose the link to its pull
    # request or its oldest review decisions, and a first review that asked for changes
    # could look like an approval. Before changing this, check `listForIssue` in
    # Paperclip's `work-products.ts` and `forIssue` in its `activity.ts` for a limit.
    return lambda issue_id: call(f"/api/issues/{issue_id}/{part}")


@dataclass
class _RunReader:
    """Keep the history limit with the pages that revealed it."""

    call: Callable[..., Any]
    base: str
    seen: set[str] = field(default_factory=set, init=False)
    oldest: str | None = field(default=None, init=False)
    coverage: dict[str, Any] = field(default_factory=dict, init=False)

    def __call__(self, page: int, limit: int) -> Any:
        if page > 1 and len(self.seen) < RUN_PAGE:
            return []
        offset = (page - 1) * RUN_PAGE
        rows = self.call(f"{self.base}/heartbeat-runs?limit={RUN_PAGE}&offset={offset}")
        fresh = _fresh(rows, self.seen)
        if fresh and len(fresh) == len(rows) and isinstance(fresh[-1], dict):
            self.oldest = fresh[-1].get("createdAt") or fresh[-1].get("startedAt")
        if rows and len(fresh) < limit and len(rows) == RUN_PAGE:
            self.coverage["runHistorySince"] = self.oldest
            print(
                "campo advisory collect: this Paperclip version only returns the newest "
                f"{len(self.seen)} runs; older activity, cost and failures are missing",
                file=sys.stderr,
            )
        return fresh


def live_readers(settings: "LiveSettings") -> Readers:
    """Build the injected callables that read a live sandbox or host over HTTP.

    Kept apart from `collect_bundles` so the assembly logic stays pure and the one
    place that constructs authenticated clients is easy to audit.
    """
    from control_plane.clients.paperclip import PaperclipClient
    from control_plane.git_provider import create_provider

    # A 500+ issue sandbox can take well over the 15s default to answer one
    # filtered page, so the live client uses a longer timeout than the shared
    # default. Retest against a large sandbox before lowering this.
    paperclip = PaperclipClient(
        settings.paperclip_url, settings.paperclip_token, timeout=60
    )
    if settings.git_ca_file:
        provider = create_provider(
            settings.git_provider,
            settings.git_url,
            settings.git_token,
            cafile=settings.git_ca_file,
            timeout=60,
        )
    else:
        provider = create_provider(
            settings.git_provider,
            settings.git_url,
            settings.git_token,
            timeout=60,
        )
    base = f"/api/companies/{settings.company_id}"
    owner, name = settings.repo.split("/", 1)
    # Page each status separately so a 500+ issue sandbox never
    # triggers the unfiltered `/issues` read that times out. Track seen ids per
    # collection so deployments that ignore `page=` stop cleanly after page 1.
    statuses = ("done", "in_progress", *THROUGHPUT_STATES)
    seen_issues: set[str] = set()

    def list_issues(page: int, limit: int) -> Any:
        # Paperclip pages by `offset` and ignores `page`. Sorting by ID keeps pages
        # stable while agents update tasks.
        rows = [
            row
            for status in statuses
            for row in paperclip.call(
                f"{base}/issues?status={status}&limit={limit}"
                f"&offset={(page - 1) * limit}&sortField=id&sortDir=asc"
            )
        ]
        # Return repeats of a partly new page: a shorter page would end the read early.
        return rows if _fresh(rows, seen_issues) else []

    def list_agents(page: int, limit: int) -> Any:
        del limit  # the agents collection is small and unpaged
        return [] if page > 1 else paperclip.call(f"{base}/agents")

    def list_comments(issue_id: str, page: int, limit: int) -> Any:
        return (
            []
            if page > 1
            else paperclip.call(
                f"/api/issues/{issue_id}/comments?page={page}&limit={limit}"
            )
        )

    def get_pull(number: int) -> Any:
        return provider.get_pull(owner, name, number)

    def list_reviews(number: int, page: int, limit: int) -> Any:
        del limit
        # The Git provider already paginates every page; return [] on page > 1
        # so `_paginate` never duplicates a PR with >= limit reviews.
        return [] if page > 1 else provider.list_reviews(owner, name, number)

    def get_status(sha: str) -> Any:
        return provider.get_combined_status(owner, name, sha)

    readers = Readers(
        list_issues,
        list_agents,
        _RunReader(paperclip.call, base),
        list_comments,
        get_pull,
        list_reviews,
        get_status,
    )
    # Campo gives every agent its own Forgejo account, so Forgejo names the author.
    if settings.git_provider == "forgejo":
        return readers
    return SharedAccountReaders(
        **vars(readers),
        list_products=_issue_reader(paperclip.call, "work-products"),
        list_activity=_issue_reader(paperclip.call, "activity"),
        repo=settings.repo,
    )


def with_check_name(readers: Readers, name: str) -> Readers:
    """Report the project's own check as `campo/check`, which the delivery rules read."""

    def get_status(sha: str) -> Any:
        combined = readers.get_status(sha)
        if not isinstance(combined, dict):
            return combined
        rows = [
            row | {"context": states.CHECK}
            if isinstance(row, dict) and row.get("context") == name
            else row
            for row in combined.get("statuses") or []
        ]
        return combined | {"statuses": rows}

    return replace(readers, get_status=get_status)


@dataclass(frozen=True)
class LiveSettings:  # pylint: disable=too-many-instance-attributes
    """Connection settings for a live read; carries tokens but never logs them."""

    paperclip_url: str
    paperclip_token: str
    company_id: str
    repo: str
    git_url: str
    git_token: str
    git_provider: str = "forgejo"
    git_ca_file: str | None = None
