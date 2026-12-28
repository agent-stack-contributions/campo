"""Show team activity and linked deliveries over a selected time window."""

from collections import Counter, defaultdict
from datetime import UTC, datetime
from urllib.parse import urlsplit

from control_plane.advisory.telemetry_runs import _outcome
from control_plane.advisory.trace import Row, _moment, _rows, _text

Span = tuple[datetime, datetime]


def _activity(spans: list[tuple[str, Span]], window: Span) -> Row:
    start, end = window
    events: dict[datetime, Counter[str]] = defaultdict(Counter)
    for worker, (left, right) in spans:
        left, right = max(start, left), min(end, right)
        if left < right:
            events[left][worker] += 1
            events[right][worker] -= 1
    # Count overlapping runs on one worker once. Apply ties as one change.
    active: Counter[str] = Counter()
    idle: list[Span] = []
    previous = start
    peak = 0
    seconds = 0.0
    for at in sorted(events.keys() | {end}):
        seconds += len(active) * (at - previous).total_seconds()
        if not active and previous < at:
            idle.append((previous, at))
        for worker, change in events[at].items():
            active[worker] += change
            if not active[worker]:
                del active[worker]
        peak = max(peak, len(active))
        previous = at
    return {
        "peak_workers": peak,
        "mean_workers": seconds / (end - start).total_seconds(),
        "idle_minutes": sum((b - a).total_seconds() for a, b in idle) / 60,
        "idle_intervals": [[a.isoformat(), b.isoformat()] for a, b in idle],
    }


def _wait(bundles: list[Row], window: Span) -> float | None:
    spans = []
    for bundle in bundles:
        rows = _rows(bundle, "readyWithoutWorker")
        if rows is None:
            return None
        for row in rows:
            a, b = _moment(row.get("start")), _moment(row.get("end"))
            if not a or not b or b <= a:
                return None
            spans.append((a, b))
    # Union across tasks, even when other workers are running.
    cursor, end = window
    seconds = 0.0
    for a, b in sorted(spans):
        seconds += max(0.0, (min(b, end) - max(a, cursor)).total_seconds())
        cursor = max(cursor, b)
    return seconds / 60


def _receipts(bundles: list[Row], window: Span) -> list[Row]:
    receipts: dict[str, Row] = {}
    for bundle in bundles:
        rows = list(_rows(bundle, "deliveries") or [])
        pull = bundle.get("pull")
        if isinstance(pull, dict) and pull.get("merged") is not False:
            rows.append(
                {
                    "kind": "merged_change",
                    "at": pull.get("merged_at"),
                    "url": pull.get("html_url"),
                }
            )
        for row in rows:
            when = _moment(row.get("at"))
            if not when or not window[0] <= when < window[1]:
                continue
            if row.get("kind") not in (
                "merged_change",
                "verified_release",
                "published_decision",
            ):
                continue
            url = _text(row.get("url"))
            if not url or not url.isprintable():
                continue
            link = urlsplit(url)
            if (
                link.scheme in ("https", "http")
                and link.hostname
                and link.username is None
            ):
                key = link._replace(fragment="", query="").geturl().rstrip("/")
                receipts[key] = {"kind": row["kind"], "url": key}
    return [receipts[key] for key in sorted(receipts)]


def _runs(bundles: list[Row], window: Span) -> Row:
    start, end = window
    spans = []
    # An older run missing from the export can still overlap any later window.
    if any("runHistorySince" in bundle for bundle in bundles):
        return dict.fromkeys(
            ("successful_runs", "monitor_wakes", "retries", *_activity([], window))
        )
    incomplete = False
    successes = monitors = retries = 0
    for run in (r for bundle in bundles for r in bundle["runs"]):
        reason = run.get("wakeReason")
        if (
            run.get("setupProbe") is True
            or reason == "setup_probe"
            or run.get("status") in ("pending", "queued")
            or (
                run.get("status") in ("cancelled", "scheduled_retry")
                and run.get("startedAt") is None
            )
        ):
            continue
        a, b = _moment(run.get("startedAt")), _moment(run.get("finishedAt"))
        if b and start <= b < end and _outcome(run) == "succeeded":
            successes += 1
        if a and start <= a < end:
            monitors += int(reason == "issue_monitor_due")
            retries += int(bool(_text(run.get("retryOfRunId"))))
        if b is None and run.get("status") == "running":
            b = end
        if (a and a >= end) or (b and b <= start):
            continue
        worker = _text(run.get("agentId"))
        if not worker or not a or not b or a > b:
            incomplete = True
            continue
        spans.append((worker, (a, b)))
    activity = _activity(spans, window)
    return {
        "successful_runs": successes,
        "monitor_wakes": monitors,
        "retries": retries,
        **{key: None if incomplete else value for key, value in activity.items()},
    }


def report(bundles: list[Row], since: datetime | None, as_of: datetime) -> Row:
    if since is None or since >= as_of:
        raise ValueError("invalid window")
    window = (since.astimezone(UTC), as_of.astimezone(UTC))
    groups = defaultdict(list)
    for bundle in bundles:
        groups[_text(bundle["issue"].get("teamId"))].append(bundle)
    teams = []
    for name, group in groups.items():
        receipts = _receipts(group, window)
        teams.append(
            {
                "team": name,
                **_runs(group, window),
                "ready_without_worker_minutes": _wait(group, window),
                # Missing links do not prove zero delivery (especially in --runs-only
                # exports that skip comments and Git reads), so emit None (unknown)
                # rather than 0 to avoid reporting unlinked exports as zero output.
                "linked_deliveries": len(receipts) or None,
                "receipts": receipts,
            }
        )
    return {
        "schema": "campo-team-throughput/1",
        "since": window[0].isoformat(),
        "as_of": window[1].isoformat(),
        "teams": teams,
    }


def render(data: Row) -> str:
    lines = [f"Team throughput {data['since']} to {data['as_of']} (observed counts)"]
    for row in data["teams"]:
        team = ascii(row["team"]) if row["team"] else "[unknown]"
        values = {k: "unknown" if v is None else v for k, v in row.items()}
        lines.append(
            f"Team {team}: "
            + (
                "{successful_runs} successful runs | mean {mean_workers}, peak {peak_workers} workers | "
                "{idle_minutes} idle min | {ready_without_worker_minutes} ready min without a worker | "
                "{monitor_wakes} monitor wakes | {retries} retries | linked deliveries: {linked_deliveries}"
            ).format_map(values)
        )
        lines.extend(f"  Idle: {a} to {b}" for a, b in row["idle_intervals"] or [])
        lines.extend(f"  {r['kind']}: {r['url']}" for r in row["receipts"])
    return "\n".join(lines)
