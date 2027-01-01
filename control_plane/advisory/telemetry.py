"""Read-only delivery telemetry over a cohort of local advisory trace bundles."""

import argparse
import json
from collections import defaultdict
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from control_plane.advisory import throughput
from control_plane.advisory.paperclip_evidence import clean_label
from control_plane.advisory.telemetry_runs import Run, parse_run, summarize_runs
from control_plane.advisory.telemetry_tasks import WINDOWS, Task, parse_task
from control_plane.advisory.trace import Row, _moment, _rows, _text, _usage

SCHEMA = "campo-delivery-telemetry/1"


@dataclass
class Cohort:
    runs: list[Run] = field(default_factory=list)
    tasks: list[Task] = field(default_factory=list)

    def summary(self) -> Row:
        rounds = [t.rounds for t in self.tasks if t.rounds is not None]
        catches = [t.catches for t in self.tasks if t.catches is not None]
        return {
            "tasks_total": len(self.tasks),
            "completed_tasks": sum(t.completed for t in self.tasks),
            **summarize_runs(self.runs),
            "review_rounds_to_approval": {
                "tasks_measured": len(rounds),
                "mean": sum(rounds) / len(rounds) if rounds else None,
                "max": max(rounds, default=None),
            },
            "agent_review_catches": {
                "tasks_measured": len(catches),
                "count": sum(catches) if catches else None,
            },
            "follow_up_fix_rate": {f"{days}d": self.fix_rate(days) for days in WINDOWS},
        }

    def fix_rate(self, days: int) -> Row:
        measured = [task.fixes[days] for task in self.tasks if days in task.fixes]
        return {
            "tasks_measured": len(measured),
            "tasks_with_fixes": sum(measured),
            "rate": sum(measured) / len(measured) if measured else None,
        }


# Allowlist of known wake reasons so provider text and free-form operator notes
# stay out of reports (anything unrecognized collapses to "other").
# Source: Paperclip runtime wakes plus Campo's patches under
# components/orchestration/paperclip/image/ (paperclip-external-job-handoffs,
# paperclip-chat-workflow-publication-reliability, and
# paperclip-task-drain-survives-restart) and setup_probe. Paperclip emits
# `issue_monitor_due` on the wire, not bare `monitor_due`. Before changing this
# set, check those patches and live heartbeat_runs wake reasons, and never add
# free-form user strings.
WAKE_REASONS = {
    "issue_assigned",
    "issue_commented",
    "issue_reopened",
    "issue_status_changed",
    "issue_monitor_due",
    "issue_monitor_recovery",
    "issue_child_blocked",
    "issue_unblock_requested",
    "issue_disposition_repair",
    "external_job_completed",
    "setup_probe",
    "heartbeat_timer",
    "timer",
    "manual",
    "routine_triggered",
    "issue_unblocked",
    "issue_mentioned",
    "issue_comment_mentioned",
}


def _labels(run: Row, agents: Row) -> tuple[str | None, ...]:
    agent_id = _text(run.get("agentId"))
    agent = agents.get(agent_id) if agent_id is not None else None
    identity = _text(agent.get("campoIdentity")) if isinstance(agent, dict) else None
    role = clean_label(agent.get("campoRole")) if isinstance(agent, dict) else None
    wake = clean_label(run.get("wakeReason"))
    if wake and wake not in WAKE_REASONS:
        wake = "other"
    return identity, _usage(run, "model"), role, wake


def _unique(seen: set[str], key: str | None) -> None:
    if key is not None:
        if key in seen:
            raise ValueError("duplicate task or run identifier")
        seen.add(key)


def _bundle_parts(bundle: Any) -> tuple[Row, list[Row], Row]:
    issue = bundle.get("issue") if isinstance(bundle, dict) else None
    if not isinstance(issue, dict) or _text(issue.get("identifier")) is None:
        raise ValueError("bundle needs an issue identifier")
    runs = _rows(bundle, "runs")
    if runs is None:
        raise ValueError("bundle needs the complete runs list")
    agents = bundle.get("agents", {})
    if not isinstance(agents, dict) or not all(
        isinstance(a, dict) for a in agents.values()
    ):
        raise ValueError("agents must map ids to objects")
    return issue, runs, agents


def _validated(bundles: Any) -> Iterator[tuple[Row, Row, list[Row], Row]]:
    if not isinstance(bundles, list):
        raise ValueError("expected a list of bundles")
    issues: set[str] = set()
    run_ids: set[str] = set()
    for bundle in bundles:
        issue, raw_runs, agents = _bundle_parts(bundle)
        _unique(issues, issue["identifier"])
        for raw in raw_runs:
            _unique(run_ids, _text(raw.get("id")))
        yield bundle, issue, raw_runs, agents


def aggregate(bundles: Any, *, as_of: datetime) -> Row:
    """Group run metrics individually and task metrics by unambiguous attribution."""
    if not isinstance(bundles, list) or as_of.utcoffset() is None:
        raise ValueError("expected a list of bundles and an offset-aware as_of")
    total = Cohort()
    dimensions: dict[str, defaultdict[str | None, Cohort]] = {
        "by_identity": defaultdict(Cohort),
        "by_model": defaultdict(Cohort),
        "by_role": defaultdict(Cohort),
        "by_wake_reason": defaultdict(Cohort),
    }
    unmatched = None
    activity_only = 0
    for bundle, issue, raw_runs, agents in _validated(bundles):
        if "unmatchedRuns" in bundle:
            count = bundle["unmatchedRuns"]
            if type(count) is not int or count < 0:
                raise ValueError("invalid unmatched run count")
            unmatched = (unmatched or 0) + count
        if bundle.get("throughputOnly") is True:
            activity_only += len(raw_runs)
            continue
        task = parse_task(issue, bundle, as_of)
        total.tasks.append(task)
        labels: dict[str, set[str | None]] = {axis: set() for axis in dimensions}
        for raw in raw_runs:
            run = parse_run(raw)
            total.runs.append(run)
            for axis, label in zip(dimensions, _labels(raw, agents), strict=True):
                dimensions[axis][label].runs.append(run)
                labels[axis].add(label)
        for axis, seen in labels.items():
            owner = next(iter(seen)) if len(seen) == 1 else None
            dimensions[axis][owner].tasks.append(task)
    return {
        "schema": SCHEMA,
        "as_of": as_of.isoformat(),
        "total": total.summary(),
        "excluded_runs": {"unmatched": unmatched, "activity_only": activity_only},
        **{
            axis: [
                {"name": label, **groups[label].summary()}
                for label in sorted(
                    groups, key=lambda label: (label is None, label or "")
                )
            ]
            for axis, groups in dimensions.items()
        },
    }


def _display(value: Any) -> str:
    return "-" if value is None else str(value)


def _table_row(axis: str, stats: Row) -> list[str]:
    def cost(mode: str) -> str:
        bucket = stats["billing"][mode]
        return f"{_display(bucket['cost_usd'])} ({bucket['runs_reporting_cost']}/{bucket['runs']})"

    def fixes(window: str) -> str:
        rate = stats["follow_up_fix_rate"][window]
        return (
            f"{rate['tasks_with_fixes']}/{rate['tasks_measured']}"
            if rate["tasks_measured"]
            else "-"
        )

    rounds, catches = stats["review_rounds_to_approval"], stats["agent_review_catches"]
    mean = f"{rounds['mean']:.2f}" if rounds["mean"] is not None else "-"
    name = stats.get("name", "all")
    label = ascii(name)[1:-1] if name is not None else "[unattributed]"
    return [
        axis,
        label,
        str(stats["completed_tasks"]),
        str(stats["runs_total"]),
        str(stats["runs_failed"]),
        str(stats["runs_timed_out"]),
        cost("api"),
        cost("subscription"),
        cost("unknown"),
        f"{mean} ({rounds['tasks_measured']})",
        f"{_display(catches['count'])} ({catches['tasks_measured']})",
        fixes("7d"),
        fixes("14d"),
    ]


def render_table(report: Row) -> str:
    rows = [
        [
            "View",
            "Group",
            "Done",
            "Runs",
            "Failed",
            "Timeout",
            "API USD",
            "Sub USD",
            "Other USD",
            "Rounds (n)",
            "Catches (n)",
            "Fix 7d",
            "Fix 14d",
        ],
        _table_row("total", report["total"]),
    ]
    for axis, label in (
        ("by_identity", "identity"),
        ("by_model", "model"),
        ("by_role", "role"),
        ("by_wake_reason", "wake reason"),
    ):
        rows.extend(_table_row(label, stats) for stats in report[axis])
    widths = [max(map(len, column)) for column in zip(*rows, strict=True)]
    excluded = report["excluded_runs"]
    summary = "Excluded runs: unmatched {}, activity only {}".format(
        _display(excluded["unmatched"]), excluded["activity_only"]
    )
    return (
        summary
        + "\n"
        + "\n".join(
            "  ".join(
                cell.ljust(width) for cell, width in zip(row, widths, strict=True)
            ).rstrip()
            for row in rows
        )
    )


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        prog="campo advisory telemetry", description=__doc__
    )
    parser.add_argument(
        "bundles", type=Path, help="JSON list of complete trace bundles"
    )
    parser.add_argument(
        "--as-of", required=True, help="snapshot timestamp with UTC offset"
    )
    parser.add_argument(
        "--since", help="Show team throughput from this timestamp to --as-of"
    )
    parser.add_argument("--format", choices=("text", "json"), default="text")
    args = parser.parse_args(argv)
    try:
        as_of = _moment(args.as_of)
        if as_of is None:
            raise ValueError("invalid timestamp")
        bundles = json.loads(
            args.bundles.read_text(encoding="utf-8"), parse_float=Decimal
        )
        if args.since is None:
            report = aggregate(bundles, as_of=as_of)
        else:
            checked = [item[0] for item in _validated(bundles)]
            report = throughput.report(checked, _moment(args.since), as_of)
    except (ValueError, RecursionError, OverflowError, InvalidOperation):
        parser.exit(2, "Campo delivery telemetry: invalid_input\n")
    except OSError:
        parser.exit(1, "Campo delivery telemetry: bundle_unavailable\n")
    print(
        json.dumps(report, indent=2, allow_nan=False)
        if args.format == "json"
        else throughput.render(report)
        if args.since is not None
        else render_table(report)
    )


if __name__ == "__main__":
    main()
