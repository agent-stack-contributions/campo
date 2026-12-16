"""Which quota groups and agents are available right now (M3.2-R2).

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

import re
import urllib.request
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

GATEWAY_FAILED = "hermes_gateway_run_failed"
MODEL = "campoModel"  # staffing.MODEL; not imported so this module stays pure.
# `HTTP 429` or an upstream `status 429`, as the hermes gateway writes it.
STATUS_429 = re.compile(r"\b(?:HTTP|status)\s+429\b")
# Provider wording that is a limit even when no status is present.
LIMIT_PHRASE = re.compile(
    r"hit your (?:\w+ )?limit|usage limit|rate limit|quota (?:exceeded|exhausted)",
    re.IGNORECASE,
)
# The Claude plugin refuses to spend extra usage and asks instead of calling.
EXTRA_USAGE = re.compile(r"extra[- ]usage", re.IGNORECASE)
# Paperclip's own API answers 429 too (the Lead hit one on PATCH). That is not a
# provider cooldown: the text names an API path or Paperclip itself.
PAPERCLIP_API = re.compile(
    r"/api/(?:issues|agents|companies|heartbeat)|paperclip", re.IGNORECASE
)
RESET = re.compile(
    r"resets?\s+(?:at\s+)?(\d{1,2})(?::(\d{2}))?\s*([ap]m)\s*(?:\(([^)]+)\))?",
    re.IGNORECASE,
)
UTC_NAMES = {"utc", "gmt", "z"}
# Statuses of an agent Paperclip will run. Anything else (paused, terminated,
# error, pending approval) is out for this tick.
RUNNABLE = {"idle", "running", "active"}
PAGE_SIZE = 100
MAX_PAGES = 50
PROBE_TIMEOUT = 3.0
HOURS_TO_SECONDS = 3600


@dataclass(frozen=True)
class Hit:
    """One failed run that the classifier took for a provider limit."""

    kind: str  # "provider-429" or "extra-usage"
    reset: datetime | None  # parsed reset time, if the text carried one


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
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.replace(tzinfo=UTC) if parsed.tzinfo is None else parsed


def parse_reset(text: str, after: datetime) -> datetime | None:
    """The next `resets 7:50am (UTC)` after `after`, or None.

    The text has no date, so the answer is the next occurrence of that wall
    clock after the failure. UTC is assumed only when the text says so: a
    missing or unknown zone gives None and the caller backs off instead of
    guessing hours.
    """
    found = RESET.search(text)
    if not found:
        return None
    hour, minute, meridiem, zone = found.groups()
    if not 1 <= int(hour) <= 12 or (minute and int(minute) > 59):
        return None
    tz = zone_of(zone)
    if tz is None:
        return None
    clock = int(hour) % 12 + (12 if meridiem.lower() == "pm" else 0)
    local = after.astimezone(tz)
    when = local.replace(hour=clock, minute=int(minute or 0), second=0, microsecond=0)
    if when <= local:
        when = (when.replace(tzinfo=None) + timedelta(days=1)).replace(tzinfo=tz)
    return when.astimezone(UTC)


def zone_of(name: str | None) -> Any:
    if not name:
        return None
    name = name.strip()
    if name.lower() in UTC_NAMES:
        return UTC
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        return None


def classify(run: Mapping[str, Any]) -> Hit | None:
    """Whether a failed run is a provider limit, and when it says it resets.

    A Paperclip API 429 never matches. The plain `HTTP 429` pattern needs the
    gateway's own error code, so a 429 from another source is not taken.
    """
    if run.get("status") != "failed":
        return None
    text = run.get("error")
    if not isinstance(text, str) or PAPERCLIP_API.search(text):
        return None
    finished = moment(run.get("finishedAt")) or moment(run.get("startedAt"))
    if run.get("errorCode") == GATEWAY_FAILED and STATUS_429.search(text):
        kind = "provider-429"
    elif LIMIT_PHRASE.search(text) and RESET.search(text):
        kind = "provider-429"
    elif EXTRA_USAGE.search(text):
        kind = "extra-usage"
    else:
        return None
    return Hit(kind, parse_reset(text, finished) if finished else None)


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
        if group is None or finished is None or now - finished > window:
            continue
        if run.get("status") == "succeeded":
            current = ledger.get(group)
            if current and finished >= current.until:
                del ledger[group]
        elif (hit := classify(run)) is not None:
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
