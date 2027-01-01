"""Which quota groups and agents are available right now.

A pure function of Paperclip data: the failed heartbeat runs of the last
`max_hours`, the agents' metadata and the model-to-quota-group map that
`config.parse` builds. Nothing is stored, so a restart or a rollback loses
nothing and the ledger is rebuilt on every tick. The only I/O is the injected
`fetch` (paged run lookback) and `probe` (local endpoint check).

Why the text is parsed: in this Paperclip a provider 429 is a failed run with
`errorCode = hermes_gateway_run_failed` and no structured rate-limit code. The
reset time appears only in the error text, so one classifier owns the format and
tests/fixtures hold the real messages. An unknown 429 wording still cools the
group for the default time, so a format change degrades to a short cooldown.
"""

import argparse
import json
import sys
import urllib.request
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from control_plane.clients.paperclip import Call, paperclip_from_env
from control_plane.routing import allowance, config, limits

GATEWAY_FAILED = limits.GATEWAY_FAILED
MODEL = "campoModel"  # staffing.MODEL; not imported so this module stays pure.
STATUS_429 = limits.STATUS_429
LIMIT_PHRASE = limits.LIMIT_PHRASE
EXTRA_USAGE = limits.EXTRA_USAGE_RE
PAPERCLIP_API = limits.PAPERCLIP_API
RESET = limits.RESET
RUNNABLE = {"idle", "running", "active"}
PAGE_SIZE = 100
MAX_PAGES = 50
PROBE_TIMEOUT = 3.0
HOURS_TO_SECONDS = 3600
Hit = limits.Hit


@dataclass(frozen=True)
class Cooldown:
    group: str
    until: datetime
    run: str  # id of the run that set it
    hits: int  # consecutive failures that count towards the backoff
    reason: str


@dataclass(frozen=True)
class Unavailable:
    agent: str
    reason: str
    until: datetime | None = None


def moment(value: object) -> datetime | None:
    """An aware UTC time from a Paperclip timestamp, or None."""
    return limits.moment(value)


def parse_reset(text: str, after: datetime) -> datetime | None:
    """The next wall-clock reset after the run's failure time."""
    return limits.parse_reset(text, after)


def zone_of(name: str | None) -> Any:
    return limits.zone_of(name)


def classify(run: Mapping[str, Any]) -> Hit | None:
    """Whether a failed run is a provider limit, using the shared parser."""
    return limits.classify_run(run)


def backoff(hits: int, config: Mapping[str, int]) -> timedelta:
    """`default_minutes * 2^(hits-1)`, clamped to `max_hours`."""
    minutes = config["default_minutes"] * 2 ** max(hits - 1, 0)
    return min(timedelta(minutes=minutes), timedelta(hours=config["max_hours"]))


def groups_of(
    agents: Iterable[Mapping[str, Any]], groups: Mapping[str, str]
) -> dict[str, str]:
    """agent id -> quota group, through `campoModel` and the catalog map."""
    out: dict[str, str] = {}
    for agent in agents:
        model = (agent.get("metadata") or {}).get(MODEL)
        if isinstance(model, str) and model in groups:
            out[str(agent["id"])] = groups[model]
    return out


def cooldowns(
    runs: Iterable[Mapping[str, Any]],
    agent_groups: Mapping[str, str],
    config: Mapping[str, int],
    now: datetime,
) -> dict[str, Cooldown]:
    """The quota groups that are cooling at `now`, keyed by group.

    Per group, runs are read oldest first:
    * a provider failure sets the cooldown to its reset time, or to the backoff
      when the text has none. The reset is clamped to `max_hours`;
    * a failure that started inside the running cooldown was avoidable (another
      member of the group did not know yet). It extends the cooldown but does
      not double the backoff;
    * a success that finished after the cooldown ended clears the group.
    """
    window = timedelta(hours=config["max_hours"])
    ledger: dict[str, Cooldown] = {}
    for run in sorted(runs, key=when):
        group = agent_groups.get(str(run.get("agentId")))
        finished = moment(run.get("finishedAt"))
        if group is None or finished is None:
            continue
        hit = classify(run) if run.get("status") == "failed" else None
        if now - finished > window:
            continue
        if run.get("status") == "succeeded":
            current = ledger.get(group)
            if current and finished >= current.until:
                del ledger[group]
        elif hit is not None and hit.kind != limits.CREDIT_402:
            # A 402 has no automatic end time and stays held for the owner.
            ledger[group] = record(ledger.get(group), group, run, hit, config)
    return {group: cd for group, cd in ledger.items() if cd.until > now}


def when(run: Mapping[str, Any]) -> datetime:
    return moment(run.get("finishedAt")) or datetime.min.replace(tzinfo=UTC)


def record(
    previous: Cooldown | None,
    group: str,
    run: Mapping[str, Any],
    hit: Hit,
    config: Mapping[str, int],
) -> Cooldown:
    finished = when(run)
    started = moment(run.get("startedAt")) or finished
    if previous is None or started >= previous.until:
        hits = 1 if previous is None else previous.hits + 1
        if previous is not None and previous.until < finished - timedelta(
            hours=config["max_hours"]
        ):
            hits = 1
    else:
        hits = previous.hits
    until = hit.reset or finished + backoff(hits, config)
    until = min(until, finished + timedelta(hours=config["max_hours"]))
    if previous is not None and started < previous.until:
        until = max(until, previous.until)
    why = f"{hit.kind} until {until:%Y-%m-%dT%H:%MZ}" + (
        "" if hit.reset else " (default backoff)"
    )
    return Cooldown(group, until, str(run.get("id")), hits, why)


def lookback(
    fetch: Callable[[int, int], list[dict[str, Any]]],
    now: datetime,
    max_hours: int,
) -> tuple[list[dict[str, Any]], bool]:
    """Every run inside the window, paged. Returns (runs, truncated).

    `fetch(offset, limit)` returns one page newest first. Paging stops at a short
    page, at a page that is entirely older than the window, at a page with no
    run that was not already seen (an API that ignores `offset`), or after
    MAX_PAGES. Only the last case reports truncated=True.
    """
    cutoff = now - timedelta(hours=max_hours)
    seen: dict[str, dict[str, Any]] = {}
    for page in range(MAX_PAGES):
        rows = fetch(page * PAGE_SIZE, PAGE_SIZE)
        fresh = [row for row in rows if str(row.get("id")) not in seen]
        for row in fresh:
            seen[str(row.get("id"))] = row
        stamps = [moment(row.get("createdAt")) for row in rows]
        if (
            len(rows) < PAGE_SIZE
            or not fresh
            or all(stamp is not None and stamp < cutoff for stamp in stamps)
        ):
            return list(seen.values()), False
    return list(seen.values()), True


def models_probe(
    timeout: float = PROBE_TIMEOUT,
    opener: Callable[..., Any] = urllib.request.urlopen,
) -> Callable[[str], bool]:
    """A probe that GETs `<base>/models` with a short timeout."""

    def probe(base: str) -> bool:
        url = base.rstrip("/") + "/models"
        if not url.startswith(("http://", "https://")):
            return False
        try:
            with opener(url, timeout=timeout) as reply:
                return 200 <= int(reply.status) < 300
        except (OSError, ValueError):
            return False

    return probe


def availability(
    agents: Iterable[Mapping[str, Any]],
    groups: Mapping[str, str],
    cooling: Mapping[str, Cooldown],
    local: Mapping[str, str],
    probe: Callable[[str], bool],
) -> dict[str, Unavailable]:
    """The agents that cannot take work this tick, keyed by agent id.

    `local` maps a catalog key without a key file to its base URL
    (`.../v1`). Each URL is probed at most once per call. A missing agent in
    the result is available.
    """
    out: dict[str, Unavailable] = {}
    probed: dict[str, bool] = {}
    for agent in agents:
        who = str(agent["id"])
        state = unavailable(agent, groups, cooling, local, probe, probed)
        if state is not None:
            out[who] = state
    return out


def unavailable(  # noqa: PLR0913
    agent: Mapping[str, Any],
    groups: Mapping[str, str],
    cooling: Mapping[str, Cooldown],
    local: Mapping[str, str],
    probe: Callable[[str], bool],
    probed: dict[str, bool],
) -> Unavailable | None:
    who = str(agent["id"])
    if agent.get("pausedAt") or agent.get("status") not in RUNNABLE:
        return Unavailable(who, f"agent status is {agent.get('status')}")
    model = (agent.get("metadata") or {}).get(MODEL)
    if not isinstance(model, str) or model not in groups:
        return Unavailable(who, "no pooled model in its metadata")
    cooled = cooling.get(groups[model])
    if cooled is not None:
        return Unavailable(
            who, f"quota group {cooled.group}: {cooled.reason}", cooled.until
        )
    url = local.get(model)
    if url is not None:
        if url not in probed:
            probed[url] = probe(url)
        if not probed[url]:
            return Unavailable(who, f"local endpoint {url} did not answer")
    return None


# The quota and health pause/reconcile helpers moved to `pauses` to keep this
# module under the line limit. They are re-exported here so existing callers
# keep working; the import is lazy to avoid an import cycle (pauses imports
# this module for `moment`, `MODEL` and the pause-reason constants).
_MOVED = frozenset(
    {
        "MODEL_UNAVAILABLE",
        "PAUSE_REASON",
        "RESUMES_AT",
        "QUOTA",
        "MANUAL",
        "QuotaPause",
        "parse_resets_at",
        "pause_reason",
        "resumes_at",
        "quota_pauses",
        "due_resumes",
        "model_pauses",
        "model_resumes",
        "reconcile_pauses",
    }
)


def __getattr__(name: str) -> Any:
    if name in _MOVED:
        from control_plane.routing import pauses

        return getattr(pauses, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def company_runs(
    api: Callable[..., Any], company: str, config: Mapping[str, int], now: datetime
) -> list[dict[str, Any]]:
    """Read one company's bounded heartbeat ledger for routing and recovery."""
    from urllib.parse import urlencode

    def fetch(offset: int, limit: int) -> list[dict[str, Any]]:
        query = urlencode({"limit": limit, "offset": offset})
        return api(f"/api/companies/{company}/heartbeat-runs?{query}") or []

    runs, truncated = lookback(fetch, now, config["max_hours"])
    if truncated:
        raise RuntimeError(
            "heartbeat-run lookback truncated at "
            f"{MAX_PAGES * PAGE_SIZE} runs; holding routing on an incomplete ledger"
        )
    return runs


def report(
    api: Call, company: str, path: Path, reviewer_pool: str, now: datetime
) -> list[dict[str, Any]]:
    """Report eligible identities, quota groups, and coverage gaps by role."""
    from control_plane.routing import router

    routing = json.loads(path.read_text(encoding="utf-8"))
    pools = routing["pools"]
    # Direct roles such as lead need not be pools. Include them only in this view.
    agents = api(f"/api/companies/{company}/agents") or []
    for agent in agents:
        role = (agent.get("metadata") or {}).get("campoRole")
        if isinstance(role, str) and role.strip():
            # A higher floor would hide juniors in direct roles. Use the usual
            # limits so busy members do not count as spare capacity. Retest
            # juniors and members at their limit before changing either default.
            pools.setdefault(
                role,
                {
                    "models": [],
                    "default_tier": "junior",
                    "max_open": config.DEFAULT_MAX_OPEN,
                },
            )
    facts = router.gather(api, router.Place(company, ""), routing, now, agents=agents)
    groups = groups_of(facts.by_id.values(), routing["groups"])
    if routing.get("allowance"):
        facts.context.preference = allowance.read(
            groups, path, routing, now, facts, reviewer_pool
        )
    rows = []
    for role in sorted(pools):
        result, ids = router.pick({"labels": []}, role, routing, facts, [], now)
        candidates = result["ranking"]
        names = sorted({groups[ids[name]] for name in candidates})
        gap = None
        if len(candidates) < 2:
            gap = "one eligible identity" if candidates else "none available"
        elif len(names) == 1:
            gap = "one quota group"
        rows.append(
            {
                "role": role,
                "eligible": candidates,
                "groups": names,
                "gap": gap,
                "suggested_group": groups[ids[candidates[0]]] if candidates else None,
                "reason": result.get("allowance", "allowance off"),
            }
        )
    return rows


def main(argv: list[str] | None = None) -> None:
    """CLI entry point for read-only role-coverage status reporting."""
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    status = sub.add_parser("status", help="Show eligible identities and gaps by role.")
    # Match the company and routing file used by delivery so account limits
    # apply to the right roster. Delivery exempts its reviewer pool from
    # allowance ordering. Retest reviewer order before changing these inputs.
    status.add_argument("--routing", type=Path, required=True)
    status.add_argument("--company-id", required=True)
    status.add_argument("--reviewer-pool", required=True)
    args = parser.parse_args(argv)
    print(
        json.dumps(
            report(
                paperclip_from_env(),
                args.company_id,
                args.routing,
                args.reviewer_pool,
                datetime.now(UTC),
            ),
            indent=2,
        )
    )


if __name__ == "__main__":
    main(sys.argv[1:])
