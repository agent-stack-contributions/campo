"""Shared advisory statistics and recommendation floor."""

from math import sqrt
from typing import Any

Row = dict[str, Any]
FLOOR = 5


def wilson(accepted: int, total: int) -> list[float] | None:
    if not total:
        return None
    z = 1.959963984540054
    p = accepted / total
    center = p + z**2 / (2 * total)
    width = z * sqrt(p * (1 - p) / total + z**2 / (4 * total**2))
    scale = 1 + z**2 / total
    return [max(0.0, (center - width) / scale), min(1.0, (center + width) / scale)]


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
