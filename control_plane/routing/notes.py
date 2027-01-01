"""The text of the router's ticket comments."""

from collections.abc import Mapping
from typing import Any


def skipped(
    result: Mapping[str, Any], facts: Any, by_identity: Mapping[str, str]
) -> list[str]:
    lines = []
    for item in result["candidates"]:
        if item["status"] == "candidate":
            continue
        why = item["status"]
        state = facts.unavailable.get(by_identity[item["identity"]])
        if item["status"] == "unavailable" and state is not None:
            why = state.reason
        lines.append(f"{item['identity']}: {why}")
    return lines


def explanation(
    result: Mapping[str, Any],
    facts: Any,
    by_identity: Mapping[str, str],
    previous: str,
) -> str:
    lines = [
        f"Routed to {result['selected']} from pool {result['pool']} "
        f"(tier {result['tier']}, reason: {result['reason']}).",
        f"Ranking: {', '.join(result['ranking'])}.",
    ]
    snapshot = result["snapshot"]
    reasons = result["track_record"]["skip_reasons"]
    if snapshot["status"] != "ok":
        lines.append(f"Track record: {facts.context.scores.reason}.")
    else:
        records = "; ".join(
            f"{item['identity']}: n={item['n']}, score={item['score']}"
            for item in result["candidates"]
            if item["status"] == "candidate"
        )
        suffix = f"; {', '.join(reasons)}" if reasons else ""
        lines.append(
            f"Track record ({snapshot['age_seconds']}s old{suffix}): {records}."
        )
    if previous:
        lines.append("Moved from a member that became unavailable.")
    rest = skipped(result, facts, by_identity)
    if rest:
        lines.append("Skipped: " + "; ".join(rest) + ".")
    if facts.cooling:
        lines.append(
            "Cooling: "
            + "; ".join(f"{g} until {c.until:%H:%MZ}" for g, c in facts.cooling.items())
            + "."
        )
    if result.get("allowance"):
        lines.append(result["allowance"])
    return "\n".join(lines)
