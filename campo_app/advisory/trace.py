"""Read-only trace of a real Campo task run for docs/advisory.md.

Unmeasured fields are the string "unknown". Nothing is estimated or inferred.
"""

import argparse
import json
import math
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Never

UNKNOWN = "unknown"
VERDICT_STATES = {"APPROVED", "REQUEST_CHANGES"}
Row = dict[str, Any]


def _text(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def _moment(value: Any) -> datetime | None:
    text = _text(value)
    if text is None:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else None


def _cost(value: Any) -> Decimal | None:
    if isinstance(value, bool) or not isinstance(value, int | float | str):
        return None
    try:
        amount = Decimal(str(value))
    except InvalidOperation:
        return None
    if not amount.is_finite() or (
        isinstance(value, float) and not math.isfinite(value)
    ):
        raise ValueError("costUsd must be finite")
    return amount if amount >= 0 else None


def _rows(bundle: Row, key: str) -> list[Row] | None:
    """Return a list of objects, None when absent; reject any other shape."""
    value = bundle.get(key)
    if value is None:
        return None
    if not isinstance(value, list) or not all(isinstance(i, dict) for i in value):
        raise ValueError(f"{key} must be a list of objects")
    return value


def _names(bundle: Row) -> dict[str, str]:
    value = bundle.get("agent_names")
    if value is None:
        return {}
    if not isinstance(value, dict) or not all(
        isinstance(v, str) for v in value.values()
    ):
        raise ValueError("agent_names must map ids to strings")
    return value


def _line(value: str) -> str:
    return " ".join(value.split())


def _usage(run: Row, key: str) -> str | None:
    usage = run.get("usageJson")
    return _text(usage.get(key)) if isinstance(usage, dict) else None


def agents_and_models(runs: list[Row] | None, names: dict[str, str]) -> Any:
    if runs is None:
        return UNKNOWN
    seen: dict[tuple[str, str, str], Row] = {}
    for run in runs:
        agent_id = _text(run.get("agentId")) or UNKNOWN
        model = _usage(run, "model") or UNKNOWN
        provider = _usage(run, "provider") or UNKNOWN
        entry = seen.setdefault(
            (agent_id, model, provider),
            {
                "agent_id": agent_id,
                "agent_name": names.get(agent_id, UNKNOWN),
                "model": model,
                "provider": provider,
                "runs": 0,
            },
        )
        entry["runs"] += 1
    return sorted(
        seen.values(), key=lambda e: (e["agent_id"], e["model"], e["provider"])
    )


def reviews_summary(reviews: list[Row] | None) -> Any:
    if reviews is None:
        return {"rounds": UNKNOWN, "verdicts": UNKNOWN}
    verdicts = []
    for review in reviews:
        user, state = review.get("user"), review.get("state")
        if user is not None and not isinstance(user, dict):
            raise ValueError("review user must be an object")
        if state is not None and not isinstance(state, str):
            raise ValueError("review state must be a string")
        if state in VERDICT_STATES:
            verdicts.append(
                {
                    "reviewer": _text((user or {}).get("login")) or UNKNOWN,
                    "verdict": state,
                    "submitted_at": _text(review.get("submitted_at")) or UNKNOWN,
                }
            )
    return {"rounds": len(verdicts), "verdicts": verdicts}


def elapsed_seconds(issue: Row) -> Any:
    start = _moment(issue.get("startedAt"))
    end = _moment(issue.get("completedAt"))
    if start is None or end is None or end < start:
        return UNKNOWN
    return int((end - start).total_seconds())


def owner_relays(comments: list[Row] | None) -> Any:
    """Count comments written by a human user (not an agent)."""
    if comments is None:
        return UNKNOWN
    return sum(
        bool(_text(c.get("authorUserId"))) and not _text(c.get("authorAgentId"))
        for c in comments
    )


def reported_cost(runs: list[Row] | None) -> Row:
    if runs is None:
        return {"usd": UNKNOWN, "runs_reporting": UNKNOWN, "runs_total": UNKNOWN}
    amounts = [a for a in (_cost(r.get("costUsd")) for r in runs) if a is not None]
    total: Any = UNKNOWN
    if amounts:
        total = float(sum(amounts, Decimal(0)))
        if not math.isfinite(total):
            raise ValueError("cost total must be finite")
    return {
        "usd": total,
        "runs_reporting": len(amounts),
        "runs_total": len(runs),
    }


def build_trace(bundle: Any) -> Row:
    issue = bundle.get("issue") if isinstance(bundle, dict) else None
    if not isinstance(issue, dict):
        raise ValueError("bundle needs an issue object")
    runs = _rows(bundle, "runs")
    comments = _rows(bundle, "comments")
    reviews = _rows(bundle, "reviews")
    return {
        "task": {
            "id": _text(issue.get("identifier")) or UNKNOWN,
            "title": _text(issue.get("title")) or UNKNOWN,
        },
        "agents": agents_and_models(runs, _names(bundle)),
        "reviews": reviews_summary(reviews),
        "elapsed_seconds": elapsed_seconds(issue),
        "owner_relay_count": owner_relays(comments),
        "cost": reported_cost(runs),
    }


def render_markdown(trace: Row) -> str:
    task, reviews, cost = trace["task"], trace["reviews"], trace["cost"]
    lines = [
        f"# Trace: {_line(task['id'])} {_line(task['title'])}",
        "",
        f"- Elapsed seconds: {trace['elapsed_seconds']}",
        f"- Owner relays: {trace['owner_relay_count']}",
        f"- Review rounds: {reviews['rounds']}",
    ]
    if isinstance(reviews["verdicts"], list):
        lines.extend(
            f"  - {v['reviewer']}: {v['verdict']}" for v in reviews["verdicts"]
        )
    else:
        lines.append(f"  - verdicts: {reviews['verdicts']}")
    lines.append(
        f"- Reported cost (USD): {cost['usd']} "
        f"({cost['runs_reporting']} of {cost['runs_total']} runs reported)"
    )
    lines.append("- Agents and models:")
    if isinstance(trace["agents"], list):
        lines.extend(
            f"  - {a['agent_name']} ({a['agent_id']}): {a['model']} via {a['provider']}, {a['runs']} runs"
            for a in trace["agents"]
        )
    else:
        lines.append(f"  - {trace['agents']}")
    return "\n".join(lines)


class TraceParser(argparse.ArgumentParser):
    def error(self, message: str) -> Never:
        self.exit(2, "Campo advisory trace: invalid_arguments\n")


def main(argv: list[str]) -> None:
    parser = TraceParser(prog="campo advisory-trace", description=__doc__)
    parser.add_argument("bundle", type=Path, help="JSON bundle of read-only exports")
    parser.add_argument("--format", choices=("markdown", "json"), default="markdown")
    args = parser.parse_args(argv)
    try:
        trace = build_trace(json.loads(args.bundle.read_text(encoding="utf-8")))
    except (ValueError, RecursionError):
        parser.exit(2, "Campo advisory trace: invalid_bundle\n")
    except OSError:
        parser.exit(1, "Campo advisory trace: bundle_unavailable\n")
    print(
        json.dumps(trace, indent=2, sort_keys=True, allow_nan=False)
        if args.format == "json"
        else render_markdown(trace)
    )


if __name__ == "__main__":  # pragma: no cover
    import sys

    main(sys.argv[1:])
