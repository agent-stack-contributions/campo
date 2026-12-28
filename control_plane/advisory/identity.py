"""Per-identity aggregation of advisory traces (read-only, no network).

Input is a list of trace bundles (see trace.py). Each bundle may add:
  agents       agentId -> {"campoIdentity": str, "campoRole": str}, copied from
               Paperclip agent metadata. Identity, role and model stay separate.
  task_type    a short label chosen by whoever builds the bundle.
  defects      list of objects, one per defect found after approval.
Unmeasured values are the string "unknown". Nothing is estimated or inferred.

A task counts toward an identity only when every run came from agents that carry
that one identity. Tasks with no runs, an agent without an identity, or several
identities are counted under `unattributed` and never ranked.
"""

import argparse
import json
from datetime import UTC, datetime
from pathlib import Path
from statistics import median
from typing import Any, Never

from control_plane.advisory import scores
from control_plane.advisory.trace import (
    UNKNOWN,
    Row,
    _rows,
    _text,
    build_trace,
    measured_tokens,
)


def run_tokens(runs: list[Row] | None) -> Any:
    """Use the trace token rule and leave incomplete totals unmeasured."""
    if not runs:
        return UNKNOWN
    tokens = measured_tokens(runs)
    if tokens["runs_reporting"] != len(runs) or not all(
        isinstance(tokens[name], int) for name in ("input", "output")
    ):
        return UNKNOWN
    return tokens["input"] + tokens["output"]


def rounds_to_approval(reviews: list[Row] | None) -> tuple[Any, Any]:
    """Return (rounds up to and including the first APPROVED, rework flag)."""
    if reviews is None:
        return UNKNOWN, UNKNOWN
    verdicts = []
    for review in reviews:
        state = review.get("state")
        if state in ("APPROVED", "REQUEST_CHANGES"):
            verdicts.append(state)
    rework = "REQUEST_CHANGES" in verdicts
    if "APPROVED" not in verdicts:
        return UNKNOWN, rework if verdicts else UNKNOWN
    return verdicts.index("APPROVED") + 1, rework


def _identity(bundle: Row) -> tuple[str | None, str | None]:
    runs = _rows(bundle, "runs")
    agents = bundle.get("agents")
    if agents is not None and not isinstance(agents, dict):
        raise ValueError("agents must map ids to objects")
    if not runs:
        return None, None
    identities, roles = set(), set()
    for run in runs:
        meta = (agents or {}).get(_text(run.get("agentId")) or "")
        if meta is not None and not isinstance(meta, dict):
            raise ValueError("agents must map ids to objects")
        identity = _text((meta or {}).get("campoIdentity"))
        if identity is None:
            return None, None
        identities.add(identity)
        roles.add(_text((meta or {}).get("campoRole")) or UNKNOWN)
    if len(identities) != 1:
        return None, None
    return identities.pop(), "+".join(sorted(roles))


def task_record(bundle: Any) -> Row:
    if not isinstance(bundle, dict):
        raise ValueError("bundle must be an object")
    trace = build_trace(bundle)
    identity, role = _identity(bundle)
    rounds, rework = rounds_to_approval(_rows(bundle, "reviews"))
    defects = _rows(bundle, "defects")
    task_type = bundle.get("task_type")
    if task_type is not None and not isinstance(task_type, str):
        raise ValueError("task_type must be a string")
    return {
        "task": trace["task"]["id"],
        "identity": identity,
        "role": role,
        "task_type": " ".join((task_type or "").split()) or UNKNOWN,
        "rounds_to_approval": rounds,
        "rework": rework,
        "elapsed_seconds": trace["elapsed_seconds"],
        "defect_escapes": UNKNOWN if defects is None else len(defects),
        "tokens": run_tokens(_rows(bundle, "runs")),
        "approved": rounds != UNKNOWN,
    }


def _known(records: list[Row], key: str) -> list[Any]:
    return [r[key] for r in records if r[key] != UNKNOWN]


def _mean(values: list[Any]) -> Any:
    return round(sum(values) / len(values), 2) if values else UNKNOWN


def token_efficiency(records: list[Row]) -> Row:
    """Tokens per approved task, by task type. Only fully measured tasks count."""
    by_type: dict[str, list[Row]] = {}
    for r in records:
        by_type.setdefault(r["task_type"], []).append(r)
    out = {}
    for kind in sorted(by_type):
        rows = by_type[kind]
        measured = [r for r in rows if r["tokens"] != UNKNOWN and r["approved"]]
        total = sum(r["tokens"] for r in measured)
        out[kind] = {
            "tasks": len(rows),
            "approved_tasks_with_tokens": len(measured),
            "tokens": total if measured else UNKNOWN,
            "tokens_per_approved_task": round(total / len(measured), 2)
            if measured
            else UNKNOWN,
        }
    return out


def summarize(records: list[Row]) -> Row:
    rounds = _known(records, "rounds_to_approval")
    reworks = _known(records, "rework")
    elapsed = _known(records, "elapsed_seconds")
    escapes = _known(records, "defect_escapes")
    return {
        "tasks": len(records),
        "approved_tasks": sum(r["approved"] for r in records),
        "review_rounds_to_approval": {
            "tasks_measured": len(rounds),
            "mean": _mean(rounds),
            "max": max(rounds) if rounds else UNKNOWN,
        },
        "rework_rate": {
            "tasks_measured": len(reworks),
            "tasks_reworked": sum(reworks),
            "rate": round(sum(reworks) / len(reworks), 4) if reworks else UNKNOWN,
        },
        "elapsed_seconds": {
            "tasks_measured": len(elapsed),
            "mean": _mean(elapsed),
            "median": median(elapsed) if elapsed else UNKNOWN,
        },
        "defect_escapes": {
            "tasks_measured": len(escapes),
            "total": sum(escapes) if escapes else UNKNOWN,
        },
        "token_efficiency_by_task_type": token_efficiency(records),
    }


def aggregate(bundles: Any) -> Row:
    if not isinstance(bundles, list):
        raise ValueError("bundles must be a list")
    records = [
        task_record(b)
        for b in bundles
        if not isinstance(b, dict) or b.get("throughputOnly") is not True
    ]
    groups: dict[str, list[Row]] = {}
    for r in records:
        if r["identity"] is not None:
            groups.setdefault(r["identity"], []).append(r)
    identities = {}
    for name in sorted(groups):
        rows = groups[name]
        identities[name] = {
            "roles": sorted({r["role"] for r in rows}),
            "tasks": sorted(r["task"] for r in rows),
            **summarize(rows),
        }
    return {
        "identities": identities,
        "unattributed": sorted(r["task"] for r in records if r["identity"] is None),
    }


def render_markdown(result: Row) -> str:
    lines = ["# Per-identity trace aggregate", ""]
    for name, s in result["identities"].items():
        rw, rd = s["rework_rate"], s["review_rounds_to_approval"]
        lines += [
            f"## {name} (roles: {', '.join(s['roles'])})",
            "",
            f"- Tasks: {s['tasks']} ({s['approved_tasks']} approved)",
            f"- Review rounds to approval: mean {rd['mean']}, max {rd['max']}"
            f" ({rd['tasks_measured']} measured)",
            f"- Rework rate: {rw['rate']} ({rw['tasks_reworked']} of"
            f" {rw['tasks_measured']} measured)",
            f"- Elapsed seconds: mean {s['elapsed_seconds']['mean']}, median"
            f" {s['elapsed_seconds']['median']}"
            f" ({s['elapsed_seconds']['tasks_measured']} measured)",
            f"- Defect escapes: {s['defect_escapes']['total']}"
            f" ({s['defect_escapes']['tasks_measured']} measured)",
            "- Tokens per approved task, by task type:",
        ]
        for kind, e in s["token_efficiency_by_task_type"].items():
            lines.append(
                f"  - {kind}: {e['tokens_per_approved_task']}"
                f" ({e['approved_tasks_with_tokens']} of {e['tasks']} tasks measured)"
            )
        lines.append("")
    lines.append(f"Unattributed tasks: {', '.join(result['unattributed']) or 'none'}")
    return "\n".join(lines)


class AggregateParser(argparse.ArgumentParser):
    def error(self, message: str) -> Never:
        self.exit(2, "Campo advisory aggregate: invalid_arguments\n")


def main(argv: list[str]) -> None:
    parser = AggregateParser(prog="campo advisory identity", description=__doc__)
    parser.add_argument(
        "bundles", type=Path, help="JSON trace list or delivery collection"
    )
    parser.add_argument("--format", choices=("text", "json"), default="text")
    parser.add_argument("--allow-incomplete", action="store_true")
    parser.add_argument(
        "--snapshot-directory", type=Path, help="Publish beside routing.json"
    )
    args = parser.parse_args(argv)
    try:
        source = json.loads(args.bundles.read_text(encoding="utf-8"))
        if isinstance(source, dict):
            if not isinstance(source.get("complete"), bool):
                raise ValueError("collection needs a completeness flag")
            if not source["complete"] and not args.allow_incomplete:
                parser.exit(3, "Campo advisory aggregate: incomplete_collection\n")
            result = scores.evaluate(source)
        else:
            if args.snapshot_directory is not None:
                parser.exit(
                    2, "Campo advisory aggregate: snapshot_requires_collection\n"
                )
            result = aggregate(source)
        if args.snapshot_directory is not None:
            status = scores.publish(args.snapshot_directory, result, datetime.now(UTC))
            if status in {"collection_invalid", "collection_incomplete"}:
                parser.exit(3, f"Campo advisory aggregate: {status}\n")
    except (
        ValueError,
        RecursionError,
        OverflowError,
        TypeError,
        AttributeError,
        KeyError,
    ):
        parser.exit(2, "Campo advisory aggregate: invalid_bundle\n")
    except OSError:
        parser.exit(1, "Campo advisory aggregate: file_unavailable\n")
    print(
        json.dumps(result, indent=2, sort_keys=True, allow_nan=False)
        if args.format == "json" or isinstance(source, dict)
        else render_markdown(result)
    )
