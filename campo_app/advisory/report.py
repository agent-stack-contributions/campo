"""Read-only staffing advisory for bounded Campo code changes."""

import hashlib
import json
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime
from itertools import pairwise
from math import sqrt
from typing import Any

from campo_app.advisory.fixture_input import BUCKET, DAY, PANELS, SETUP_FIELDS, epoch

POLICY = "advisory-v1"
DAYS = 90
FLOOR = 5
VIEWS = ("setup", "agent")
COVERAGE_GAPS = [
    "cohort_completeness_unverified",
    "historical_rosters_unavailable",
    "task_run_revision_review_check_lineage_unavailable",
    "retry_elapsed_evidence_unavailable",
    "attributable_cost_sources_unavailable",
]
Row = dict[str, Any]


@dataclass(frozen=True)
class Window:
    start: int
    end: int

    @classmethod
    def ending_at(cls, captured_at: str) -> "Window":
        end = epoch(captured_at)
        return cls(end - DAYS * DAY, end)

    def contains(self, timestamp: str) -> bool:
        return self.start <= epoch(timestamp) <= self.end


def wilson(accepted: int, total: int) -> list[float] | None:
    if not total:
        return None
    z = 1.959963984540054
    p = accepted / total
    center = p + z**2 / (2 * total)
    width = z * sqrt(p * (1 - p) / total + z**2 / (4 * total**2))
    scale = 1 + z**2 / total
    return [max(0.0, (center - width) / scale), min(1.0, (center + width) / scale)]


def candidate(ref: str, rows: list[Row]) -> Row:
    observed_accepted = sum(row["outcome"] == "accepted" for row in rows)
    accepted = sum(row["verified_accepted"] for row in rows)
    gap_count = sum(bool(row["gaps"]) for row in rows)
    return {
        "id": ref,
        "accepted": accepted,
        "observed_accepted": observed_accepted,
        "finalized": len(rows),
        "unsuccessful": len(rows) - observed_accepted,
        "wilson_95": None if gap_count else wilson(accepted, len(rows)),
        "required_evidence_gaps": gap_count,
        "retry_samples": [row["retries"] for row in rows if row["retries"] is not None],
        "elapsed_seconds_samples": [
            row["elapsed_seconds"] for row in rows if row["elapsed_seconds"] is not None
        ],
        "sample_refs": [row["id"] for row in rows],
    }


def decide(candidates: list[Row], gaps: list[str], *, measured: bool) -> Row:
    reasons = list(gaps)
    if not measured:
        reasons.append("fixture_not_decision_evidence")
    if len(candidates) < 2:
        reasons.append("fewer_than_two_candidates")
    if any(row["accepted"] < FLOOR for row in candidates):
        reasons.append("below_accepted_coverage_floor")
    if any(row["required_evidence_gaps"] for row in candidates):
        reasons.append("required_row_evidence_missing")
    if not reasons:
        for row in candidates:
            if all(
                row["wilson_95"][0] > other["wilson_95"][1]
                for other in candidates
                if other is not row
            ):
                return {
                    "status": "recommend",
                    "recommendation": row["id"],
                    "reasons": [],
                    "candidates": candidates,
                }
        reasons.append("wilson_intervals_overlap_or_touch")
    return {
        "status": "insufficient_evidence",
        "recommendation": None,
        "reasons": reasons,
        "candidates": candidates,
    }


def life(row: Row, first: str, last: str, low: int, high: int) -> bool:
    return low <= epoch(row[first]) <= epoch(row[last]) <= high


def revision(row: Row) -> tuple[str, str, str]:
    return row["repo"], row["pr"], row["head"]


def latest(rows: list[Row], field: str) -> list[Row]:
    if not rows:
        return []
    newest = max(row[field] for row in rows)
    return [row for row in rows if row[field] == newest]


def check_context(rows: list[Row], context: str) -> Row:
    executions = [row for row in rows if row["context"] == context]
    observed = latest(executions, "at")
    states = {row["state"] for row in observed}
    state = (
        next(iter(states))
        if len(states) == 1
        else ("ambiguous" if states else "not_observed")
    )
    return {"context": context, "state": state, "executions": executions}


def trace_attempt(
    data: Row, attempt: Row, cutoff: int, *, shared_revision: bool = False
) -> Row:
    if shared_revision:
        return {
            **attempt,
            "checks": [check_context([], key) for key in ("test", "lint")],
            "reviews": [],
        }
    low = epoch(attempt["start"])
    checks = [
        row
        for row in data["checks"]
        if revision(row) == revision(attempt)
        and row["tested"] == attempt["head"]
        and low <= epoch(row["at"]) <= cutoff
    ]
    reviews = [
        {
            **row,
            "independent": row["actor"]
            not in {attempt["agent"], *attempt["implementers"]},
        }
        for row in data["reviews"]
        if revision(row) == revision(attempt) and low <= epoch(row["at"]) <= cutoff
    ]
    return {
        **attempt,
        "checks": [check_context(checks, key) for key in ("test", "lint")],
        "reviews": reviews,
    }


def indexed(rows: list[Row]) -> dict[str, Row]:
    return {row["id"]: row for row in rows}


def setup_valid(attempt: Row, setup: Row | None) -> bool:
    return bool(
        setup
        and setup["approved"]
        and life(attempt, "start", "end", epoch(setup["start"]), epoch(setup["end"]))
    )


def setup_roster(rows: list[Row], window: Window) -> dict[str, str]:
    canonical: dict[tuple[str, ...], str] = {}
    result = {}
    for row in sorted(rows, key=lambda row: row["id"]):
        start, end = epoch(row["start"]), epoch(row["end"])
        if (
            row["approved"]
            and start <= end
            and start <= window.end
            and end >= window.start
        ):
            identity = tuple(row[key] for key in SETUP_FIELDS)
            result[row["id"]] = canonical.setdefault(identity, row["id"])
    return result


def final_evidence(final: Row, accepted: bool) -> tuple[bool, list[str]]:
    independent = latest([row for row in final["reviews"] if row["independent"]], "at")
    approved = bool(independent) and all(
        row["state"] == "approved" for row in independent
    )
    states = {row["state"] for row in final["checks"]}
    gaps = []
    if not independent or (accepted and not approved):
        gaps.append("final_review_missing_or_inconsistent")
    if (
        not states
        or states & {"ambiguous", "not_observed"}
        or (accepted and states != {"passed"})
    ):
        gaps.append("final_exact_checks_missing_or_inconsistent")
    return bool(independent), gaps


def task_cutoff(task: Row, window: Window) -> int:
    return window.end if task["outcome"] == "open" else epoch(task["terminal"])


def trace_attempts(
    data: Row,
    attempts: list[Row],
    shared_revisions: set[tuple[str, str, str]],
    cutoff: int,
) -> list[Row]:
    ordered = sorted(attempts, key=lambda row: (row["start"], row["id"]))
    # A check at the start of the next attempt belongs to that attempt's window.
    next_starts = [epoch(row["start"]) - 1 for row in ordered[1:]] + [cutoff]
    return [
        trace_attempt(
            data,
            row,
            min(cutoff, upper),
            shared_revision=revision(row) in shared_revisions,
        )
        for row, upper in zip(ordered, next_starts, strict=False)
    ]


def lineage(
    task: Row,
    traces: list[Row],
    conflicts: set[str],
    shared_revisions: set[tuple[str, str, str]],
    cutoff: int,
) -> Row:
    clock_ok = (
        bool(traces)
        and epoch(task["start"]) < cutoff
        and all(
            life(row, "start", "end", epoch(task["start"]), cutoff) for row in traces
        )
        and all(
            a["end"] <= b["start"] and a["start"] < b["start"]
            for a, b in pairwise(traces)
        )
    )
    complete = clock_ok and task["complete"]
    conflicting_run = any(row["run"] in conflicts for row in traces)
    usable = complete and not conflicting_run
    final = traces[-1] if traces else {"reviews": [], "checks": []}
    review_ok, gaps = final_evidence(final, task["outcome"] == "accepted")
    if not complete:
        gaps.append("attempt_history_or_clock_incomplete")
    if conflicting_run:
        gaps.append("conflicting_run_lineage")
    shared_evidence = any(revision(row) in shared_revisions for row in traces)
    if shared_evidence:
        gaps.append("conflicting_revision_ownership")
    return {
        **task,
        "attempts": traces,
        "gaps": gaps,
        "verified_accepted": task["outcome"] == "accepted" and not gaps,
        "retries": len(traces) - 1 if usable else None,
        "review_rounds": len({r["id"] for row in traces for r in row["reviews"]})
        if usable and review_ok and not shared_evidence
        else None,
        "elapsed_seconds": cutoff - epoch(task["start"])
        if usable and task["outcome"] != "open"
        else None,
    }


def attribute(sample: Row, data: Row, aliases: dict[str, str]) -> Row:
    if "conflicting_run_lineage" in sample["gaps"]:
        return {"setup": None, "agent": None, "attribution": "conflicting_run_lineage"}
    attempts = sample["attempts"]
    agents = indexed(data["agents"])
    setups = indexed(data["setups"])
    agent_ids = {row["agent"] for row in attempts}
    setup_ids = {aliases.get(row["setup"]) for row in attempts}
    valid = all(setup_valid(row, setups.get(row["setup"])) for row in attempts)
    if not valid or len(agent_ids) != 1 or len(setup_ids) != 1 or None in setup_ids:
        return {"setup": None, "agent": None, "attribution": "ambiguous_or_unapproved"}
    agent_id, setup_id = next(iter(agent_ids)), next(iter(setup_ids))
    if agent_id not in agents:
        return {"setup": None, "agent": None, "attribution": "unknown_agent"}
    agent = (
        agent_id
        if aliases.get(agents[agent_id]["intended_setup"]) == setup_id
        else None
    )
    return {
        "setup": setup_id,
        "agent": agent,
        "attribution": "comparable" if agent else "outside_intended_setup",
    }


def sample_tasks(
    data: Row,
    aliases: dict[str, str],
    conflicts: set[str],
    shared_revisions: set[tuple[str, str, str]],
    window: Window,
) -> tuple[list[Row], Row]:
    samples = []
    counts = dict.fromkeys(("out_of_bucket", "out_of_window", "open", "ambiguous"), 0)
    for task in data["tasks"]:
        if task["bucket"] != BUCKET:
            counts["out_of_bucket"] += 1
        elif epoch(task["start"]) > window.end or (
            task["outcome"] != "open" and not window.contains(task["terminal"])
        ):
            counts["out_of_window"] += 1
        else:
            attempts = [
                row
                for row in data["attempts"]
                if row["task"] == task["id"] and epoch(row["start"]) <= window.end
            ]
            cutoff = task_cutoff(task, window)
            traces = trace_attempts(data, attempts, shared_revisions, cutoff)
            sample = lineage(task, traces, conflicts, shared_revisions, cutoff)
            sample.update(attribute(sample, data, aliases))
            if task["outcome"] == "open":
                counts["open"] += 1
            elif sample["setup"] is None:
                counts["ambiguous"] += 1
            samples.append(sample)
    return samples, counts


def cost_state(row: Row, runs: dict[str, Row], window: Window) -> str:
    if not window.contains(row["at"]) or epoch(row["end"]) < window.start:
        return "stale_or_outside_window"
    if row["allocation"] != "run" or len(row["runs"]) != 1:
        return "unattributed"
    attempt = runs.get(row["runs"][0])
    if attempt is None or not life(
        attempt, "start", "end", epoch(row["start"]), epoch(row["end"])
    ):
        return "unattributed"
    return "available"


def cost_panels(
    rows: list[Row], runs: dict[str, Row], window: Window | None = None
) -> Row:
    panels = {}
    for name, (label, _, _) in PANELS.items():
        receipts = [
            {**row, "status": cost_state(row, runs, window)}
            for row in rows
            if window is not None
            and row["panel"] == name
            and epoch(row["at"]) <= window.end
        ]
        cohorts = {
            tuple(
                row.get(key)
                for key in ("unit", "start", "end", "currency", "rate", "basis")
            )
            for row in receipts
            if row["status"] == "available"
        }
        panels[name] = {
            "label": label,
            "receipts": receipts,
            "observed_receipt_count": len(receipts),
            "available_receipt_count": sum(
                row["status"] == "available" for row in receipts
            ),
            "status": "unavailable"
            if not receipts
            else ("incompatible_groups" if len(cohorts) > 1 else "see_receipt_status"),
        }
    return panels


def fixture(data: Row, window: Window) -> Row:
    aliases = setup_roster(data["setups"], window)
    run_counts = Counter(row["run"] for row in data["attempts"])
    conflicts = {run for run, count in run_counts.items() if count > 1}
    # Checks and reviews name a revision, not the task or run that produced it.
    owners: dict[tuple[str, str, str], set[str]] = {}
    for row in data["attempts"]:
        if epoch(row["start"]) <= window.end:
            owners.setdefault(revision(row), set()).add(row["task"])
    shared_revisions = {key for key, tasks in owners.items() if len(tasks) > 1}
    samples, counts = sample_tasks(data, aliases, conflicts, shared_revisions, window)
    manifest = data["manifest"]
    coverage = (
        manifest["complete"]
        and epoch(manifest["coverage_start"]) <= window.start
        and epoch(manifest["coverage_end"]) == window.end
    )
    # Do not let incomplete or ambiguous trajectories disappear into the comparison.
    gaps = [] if coverage else ["incomplete_fixture_coverage"]
    if counts["ambiguous"]:
        gaps.append("ambiguous_terminal_attribution")
    if (
        conflicts
        or not {row["task"] for row in data["attempts"]}
        <= indexed(data["tasks"]).keys()
    ):
        gaps.append("conflicting_or_dangling_run_lineage")
    if shared_revisions:
        gaps.append("conflicting_revision_ownership")
    rosters = {
        "setup": sorted(set(aliases.values())),
        "agent": [row["id"] for row in data["agents"]],
    }
    decisions = {
        key: decide(
            [
                candidate(
                    ref,
                    [
                        row
                        for row in samples
                        if row[key] == ref and row["outcome"] != "open"
                    ],
                )
                for ref in rosters[key]
            ],
            gaps,
            measured=False,
        )
        for key in VIEWS
    }
    sample_runs = {
        row["run"]: row
        for sample in samples
        for row in sample["attempts"]
        if row["run"] not in conflicts
        and life(
            row, "start", "end", epoch(sample["start"]), task_cutoff(sample, window)
        )
    }
    return {
        "manifest": manifest,
        "decisions": decisions,
        "counts": counts,
        "samples": samples,
        "setup_catalog": data["setups"],
        "agent_roster": data["agents"],
        "costs": cost_panels(data["costs"], sample_runs, window),
    }


def report(data: Row | None = None) -> Row:
    as_of = data["manifest"]["captured_at"] if data is not None else None
    window = Window.ending_at(as_of) if as_of is not None else None
    result = {
        "schema": "advisory-result-v1",
        "policy": POLICY,
        "as_of": as_of,
        "bucket": BUCKET,
        "window_start": datetime.fromtimestamp(window.start, UTC).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )
        if window is not None
        else None,
        "window_days": DAYS,
        "inclusive_terminal_time": True,
        "minimum_accepted": FLOOR,
        "uncertainty": "Wilson 95% acceptance interval; coverage floor is not sufficiency",
        "MEASURED": {
            "status": "coverage_observation_only",
            "observed_at": None,
            "admitted_rows": 0,
            "population": None,
            "decisions": {
                key: decide([], COVERAGE_GAPS, measured=True) for key in VIEWS
            },
            "costs": cost_panels([], {}),
        },
        "PUBLIC": {
            "status": "unavailable",
            "source": "SWE-bench Verified",
            "reason": "no_license_verified_snapshot",
            "context_only": True,
        },
        "FIXTURE": fixture(data, window)
        if data is not None and window is not None
        else None,
    }
    serialized = json.dumps(result, sort_keys=True, separators=(",", ":"))
    result["snapshot"] = hashlib.sha256(serialized.encode()).hexdigest()
    return result
