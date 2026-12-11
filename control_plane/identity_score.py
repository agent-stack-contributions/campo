"""Shared wire contract for the optional, derived routing score cache."""

import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

SCHEMA = "campo-identity-score/1"
FILENAME = "score-snapshot.json"
# Minimum measured deliveries required before an identity's Wilson score can
# influence routing: fewer samples produce noisy rankings from 1-2 flukes,
# while a higher floor keeps new identities in neutral rotation longer.
# Re-test the n=4 vs n=5 boundary in `tests/test_identity_score.py` before
# changing this floor.
MIN_SAMPLES = 5
# Freshness ceiling for cached score snapshots: assumes the producer refreshes
# on the 6h cadence in `advisory/scores.py` (`REFRESH`), leaving ~8x headroom
# across weekend or quota pauses. Once a snapshot reaches 48h, routing silently
# falls back to neutral order so stale scores never bias assignment; check the
# producer timer cadence and `tests/test_identity_score.py` before changing this.
MAX_AGE = timedelta(hours=48)
# 5-minute skew allowance between the snapshot producer's clock and the router
# host's clock: rejects clearly corrupted/backdated-to-future timestamps without
# tripping on normal NTP drift. If producer and consumer clocks drift past 300s,
# valid snapshots are classified as "future" and routing falls back to neutral
# order; check NTP sync on both hosts before raising this bound.
FUTURE_TOLERANCE = timedelta(seconds=300)
RFC3339 = re.compile(
    r"\d{4}-\d\d-\d\d[Tt]\d\d:\d\d:\d\d(?:\.\d+)?(?:[Zz]|[+-]\d\d:[0-5]\d)", re.ASCII
)


@dataclass(frozen=True)
class Snapshot:
    status: str
    schema: str | None = None
    generated_at: str | None = None
    age_seconds: int | None = None
    scores: dict[str, dict[str, tuple[int, float | None]]] = field(default_factory=dict)

    @property
    def reason(self) -> str:
        return (
            self.status
            if self.status == "schema_mismatch"
            else "snapshot_" + self.status
        )


def timestamp(value: Any) -> datetime | None:
    if not isinstance(value, str) or not RFC3339.fullmatch(value):
        return None
    try:
        return datetime.fromisoformat(value.upper().replace("Z", "+00:00"))
    except ValueError:
        return None


def _entry(row: Any) -> tuple[int, float | None]:
    if not isinstance(row, dict) or "score" not in row:
        raise ValueError("missing score entry")
    n, score = row.get("n"), row["score"]
    if type(n) is not int or n < 0:
        raise ValueError("invalid score count")
    if score is not None and (
        type(score) not in (int, float) or not 0 <= score <= 1 or n < MIN_SAMPLES
    ):
        raise ValueError("invalid score")
    return n, None if score is None else float(score)


def validate(raw: Any, now: datetime | None = None) -> Snapshot:
    if not isinstance(raw, dict) or not isinstance(raw.get("scores"), dict):
        return Snapshot("invalid")
    schema = raw.get("schema")
    if schema != SCHEMA:
        return Snapshot("schema_mismatch", schema if isinstance(schema, str) else None)
    generated_at = raw.get("generated_at")
    moment = timestamp(generated_at)
    if moment is None:
        return Snapshot("invalid", SCHEMA)
    age = now - moment if now is not None else None
    seconds = int(age.total_seconds()) if age is not None else None
    if age is not None and age < -FUTURE_TOLERANCE:
        return Snapshot("future", SCHEMA, generated_at, seconds)
    if age is not None and age >= MAX_AGE:
        return Snapshot("stale", SCHEMA, generated_at, seconds)
    try:
        scores = {pool: _pool_scores(rows) for pool, rows in raw["scores"].items()}
    except ValueError:
        return Snapshot("invalid", SCHEMA, generated_at, seconds)
    return Snapshot("ok", SCHEMA, generated_at, seconds, scores)


def _pool_scores(rows: Any) -> dict[str, tuple[int, float | None]]:
    if not isinstance(rows, dict):
        raise ValueError("invalid score pool")
    return {identity: _entry(row) for identity, row in rows.items()}


def read(path: Path, now: datetime) -> Snapshot:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return Snapshot("missing")
    except (OSError, ValueError, RecursionError):
        return Snapshot("invalid")
    return validate(raw, now)
