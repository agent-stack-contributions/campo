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


def _poll_counts(poll_rows: list[Row], window: Span) -> tuple[int, int]:
    start, end = window
    changed = unchanged = 0
    for poll in poll_rows:
        when = _moment(poll.get("at"))
        if not when or not start <= when < end:
            continue
        if poll.get("changed") is True:
            changed += 1
        elif poll.get("changed") is False:
            unchanged += 1
    return changed, unchanged


def _run_poll_delta(run: Row) -> tuple[int, int]:
    # Paperclip's finalizeAndWake only emits wakeReason="external_job_completed" on
    # terminal outcomes (succeeded, failed, cancelled), so treat it as changed when
    # monitorChanged is missing on --runs-only exports. A producer must explicitly
    # pass monitorChanged=false (or contextSnapshot.changed=false) to mark it
    # unchanged. If Paperclip ever emits this wakeReason for non-terminal heartbeats
    # or no-op retries without changed=false, this fallback will overcount changes.
    reason, flag = run.get("wakeReason"), run.get("monitorChanged")
    if reason == "external_job_completed":
        return (0, 1) if flag is False else (1, 0)
    if reason == "issue_monitor_due":
        if flag is True:
            return (1, 0)
        if flag is False:
            return (0, 1)
    return (0, 0)


def _skip_run(run: Row) -> bool:
    reason = run.get("wakeReason")
    return (
        run.get("setupProbe") is True
        or reason == "setup_probe"
        or run.get("status") in ("pending", "queued")
        or (
            run.get("status") in ("cancelled", "scheduled_retry")
            and run.get("startedAt") is None
        )
    )


def _run_span(run: Row, start: datetime, end: datetime) -> tuple[str, Span] | bool:
    """Return a clipped worker span, True when outside the window, or False if incomplete."""
    a, b = _moment(run.get("startedAt")), _moment(run.get("finishedAt"))
    if b is None and run.get("status") == "running":
        b = end
    if (a and a >= end) or (b and b <= start):
        return True
    worker = _text(run.get("agentId"))
    if not worker or not a or not b or a > b:
        return False
    return (worker, (a, b))


def _runs(bundles: list[Row], window: Span) -> Row:
    start, end = window
    spans = []
    # An older run missing from the export can still overlap any later window.
    if any("runHistorySince" in bundle for bundle in bundles):
        return dict.fromkeys(
            (
                "successful_runs",
                "monitor_wakes",
                "external_job_wakes",
                "changed_monitor_results",
                "unchanged_monitor_polls",
                "retries",
                *_activity([], window),
            )
        )
    incomplete = False
    counts = Counter[str]()
    for bundle in bundles:
        poll_rows = _rows(bundle, "monitorPolls")
        if poll_rows is not None:
            d_chg, d_unch = _poll_counts(poll_rows, window)
            counts["changed"] += d_chg
            counts["unchanged"] += d_unch
        for run in bundle["runs"]:
            if _skip_run(run):
                continue
            _tally_run(run, window, poll_rows is None, counts)
            span = _run_span(run, start, end)
            if span is False:
                incomplete = True
            elif isinstance(span, tuple):
                spans.append(span)
    activity = _activity(spans, window)
    return {
        "successful_runs": counts["successes"],
        "monitor_wakes": counts["monitors"],
        "external_job_wakes": counts["external_wakes"],
        "changed_monitor_results": counts["changed"],
        "unchanged_monitor_polls": counts["unchanged"],
        "retries": counts["retries"],
        **{key: None if incomplete else value for key, value in activity.items()},
    }


def _tally_run(
    run: Row, window: Span, use_fallback: bool, counts: Counter[str]
) -> None:
    start, end = window
    a, b = _moment(run.get("startedAt")), _moment(run.get("finishedAt"))
    if b and start <= b < end and _outcome(run) == "succeeded":
        counts["successes"] += 1
    if a and start <= a < end:
        reason = run.get("wakeReason")
        counts["monitors"] += int(reason == "issue_monitor_due")
        counts["external_wakes"] += int(reason == "external_job_completed")
        counts["retries"] += int(bool(_text(run.get("retryOfRunId"))))
        if use_fallback:
            d_chg, d_unch = _run_poll_delta(run)
            counts["changed"] += d_chg
            counts["unchanged"] += d_unch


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
                "{monitor_wakes} monitor wakes | "
                "{external_job_wakes} external job wakes ({changed_monitor_results} changed, {unchanged_monitor_polls} unchanged) | "
                "{retries} retries | linked deliveries: {linked_deliveries}"
            ).format_map(values)
        )
        lines.extend(f"  Idle: {a} to {b}" for a, b in row["idle_intervals"] or [])
        lines.extend(f"  {r['kind']}: {r['url']}" for r in row["receipts"])
    return "\n".join(lines)
