"""Produce a private routing score snapshot from a complete delivery collection."""

import fcntl
import json
import os
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from control_plane import identity_score
from control_plane.advisory.deliveries import LANDED, delivery
from control_plane.advisory.statistics import wilson

Row = dict[str, Any]
# 90-day lookback balances recency (so older model/prompt regimes fade out)
# against sample size (so low-volume pool members still reach `MIN_SAMPLES`).
# Check how many active pool identities retain >= MIN_SAMPLES deliveries and
# re-run `tests/test_identity_score.py` before shortening or extending this.
WINDOW_DAYS = 90
REFRESH = timedelta(hours=6)
FINALIZED = (*LANDED, "abandoned")


def _scores(records: list[Row]) -> dict[str, dict[str, Row]]:
    groups: dict[tuple[str, str], list[bool | None]] = defaultdict(list)
    for row in records:
        # Exclude deliveries whose backing model could not be verified so routing
        # scores only attribute outcomes to confirmed identity+model bindings;
        # if an identity's entire sample carries `model_unverified`, it drops out
        # of scoring and routing falls back to neutral order. Before relaxing
        # this filter, verify why attribution lacked a confirmed model record.
        if row.get("outcome") in FINALIZED and "model_unverified" not in row["flags"]:
            groups[row["role"], row["identity"]].append(row["clean"])
    scores: dict[str, dict[str, Row]] = {}
    for (pool, identity), clean in sorted(groups.items()):
        unmeasured = clean.count(None)
        n = len(clean) - unmeasured
        # 20% is inclusive; compare integer counts so the boundary is exact.
        interval = (
            wilson(clean.count(True), n)
            if n >= identity_score.MIN_SAMPLES and 5 * unmeasured <= len(clean)
            else None
        )
        scores.setdefault(pool, {})[identity] = {
            "n": n,
            "score": round(interval[0], 4) if interval else None,
        }
    return scores


def evaluate(collection: Row) -> Row:
    """Keep telemetry separate; incomplete collections never emit routing scores."""
    as_of = identity_score.timestamp(collection.get("as_of"))
    if as_of is None:
        raise ValueError("collection needs an RFC 3339 as_of timestamp")
    bundles = collection.get("bundles")
    if not isinstance(bundles, list):
        raise ValueError("collection needs delivery bundles")
    complete = collection.get("complete") is True
    lower = as_of - timedelta(days=WINDOW_DAYS)
    records: dict[int, Row] = {}
    for bundle in bundles:
        if not isinstance(bundle, dict) or not isinstance(bundle.get("pull"), dict):
            raise ValueError("delivery bundle needs a pull object")
        row = delivery(bundle, as_of)
        if row is None:
            continue
        final = identity_score.timestamp(row.get("t_final"))
        if final is not None and final < lower:
            continue
        if row["pr"] in records:
            raise ValueError("duplicate PR in collection")
        records[row["pr"]] = row
    rows = [records[key] for key in sorted(records)]
    stamp = as_of.astimezone(UTC).isoformat().replace("+00:00", "Z")
    result = {
        "schema": "campo-identity-eval/1",
        "complete": complete,
        "as_of": stamp,
        "window_days": WINDOW_DAYS,
        "deliveries": rows,
    }
    if complete:
        result["score_snapshot"] = {
            "schema": identity_score.SCHEMA,
            "generated_at": stamp,
            "scores": _scores(rows),
        }
    return result


def _current(path: Path, now: datetime) -> datetime | None:
    snapshot = identity_score.read(path, now)
    return (
        identity_score.timestamp(snapshot.generated_at)
        if snapshot.status == "ok"
        else None
    )


def _replace(path: Path, snapshot: Row) -> None:
    temp = path.with_name(f"{path.name}.tmp-{os.getpid()}")
    try:
        fd = os.open(temp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(snapshot, handle, sort_keys=True, allow_nan=False)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


def publish(directory: Path, result: Row, now: datetime) -> str:
    """Single writer, never waiting on a peer or replacing good data on failure."""
    if result.get("complete") is not True:
        return "collection_incomplete"
    snapshot = result.get("score_snapshot")
    if not isinstance(snapshot, dict):
        return "collection_invalid"
    validated = identity_score.validate(snapshot, now)
    generated = identity_score.timestamp(validated.generated_at)
    if validated.status != "ok" or generated is None:
        return "collection_invalid"
    path = directory / identity_score.FILENAME
    lock = os.open(path.with_suffix(".lock"), os.O_CREAT | os.O_WRONLY, 0o600)
    try:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return "refresh_skipped_locked"
        previous = _current(path, now)
        if previous is not None and now - previous < REFRESH:
            return "refresh_not_due"
        if previous is not None and generated <= previous:
            return "collection_not_newer"
        for temp in directory.glob(f"{path.name}.tmp-*"):
            temp.unlink(missing_ok=True)
        _replace(path, snapshot)
        return "snapshot_written"
    finally:
        os.close(lock)
