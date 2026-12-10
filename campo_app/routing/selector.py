"""Pure ranking of a routing pool's members for one ticket (M3.2-R3).

`select` picks the member a pooled ticket should go to and explains the choice.
It is a pure function: no clock, no network, no Paperclip, no filesystem. The
caller (the router phase, R4) supplies the pool's members, their availability
and the track-record snapshot. The selector only orders peers that are already
eligible; it never changes eligibility, seniority or `max_open`.

Order, applied in turn:

1. the lowest seniority that is still good enough for the ticket's tier;
2. the fewest open tickets;
3. the track record, as the decile of the Wilson 95% lower bound of `clean`
   deliveries for (identity, pool), across all tiers;
4. least recently routed (never routed first);
5. the identity slug, so the order is total and reproducible.

The track record comes from the `campo-identity-score/1` snapshot defined in
`Design - Identity evaluation and comparison (M3.3a)`. A score is neutral when
the identity has fewer than five deliveries, and the key is skipped for a whole
tied group when any member of it is neutral, which keeps the order transitive.
A missing snapshot, one older than 48 h, one that cannot be read, or another
schema makes every score neutral and routing continues on the other keys. The
explanation names the reason and shows each candidate's `n`, `score` and the
snapshot age.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta
from typing import Any

Row = dict[str, Any]

SCHEMA = "campo-routing-select/1"
SCORE_SCHEMA = "campo-identity-score/1"
SENIORITY = ("junior", "standard", "senior")
SENIORITY_RANK = {name: rank for rank, name in enumerate(SENIORITY, start=1)}
MIN_SAMPLES = 5
SNAPSHOT_MAX_AGE = timedelta(hours=48)
DECILES = 10

# snapshot status -> the reason an explanation gives for a neutral group
SNAPSHOT_REASON = {
    "missing": "snapshot_missing",
    "stale": "snapshot_stale",
    "schema_mismatch": "schema_mismatch",
}


def _text(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def _count(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def _moment(value: Any) -> datetime | None:
    text = _text(value)
    if text is None:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else None


def _members(raw: Any) -> list[Row]:
    if not isinstance(raw, Sequence) or isinstance(raw, (str, bytes)):
        raise ValueError("members must be a list of objects")
    parsed: list[Row] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, dict):
            raise ValueError("each member must be an object")
        identity = _text(item.get("identity"))
        if identity is None:
            raise ValueError("each member needs an identity")
        if identity in seen:
            raise ValueError(f"duplicate member: {identity}")
        seen.add(identity)
        seniority = _text(item.get("seniority"))
        if seniority not in SENIORITY:
            raise ValueError(f"member {identity}: seniority must be one of {SENIORITY}")
        open_count = _count(item.get("open"))
        if open_count is None:
            raise ValueError(f"member {identity}: open must be a non-negative integer")
        last_routed = item.get("last_routed")
        if last_routed is not None and _moment(last_routed) is None:
            raise ValueError(f"member {identity}: last_routed must be an ISO timestamp")
        parsed.append(
            {
                "identity": identity,
                "seniority": seniority,
                "open": open_count,
                "last_routed": last_routed,
            }
        )
    return parsed


def _pool(raw: Any) -> Row:
    if not isinstance(raw, dict):
        raise ValueError("pool must be an object")
    name = _text(raw.get("name"))
    if name is None:
        raise ValueError("pool needs a name")
    default_tier = _text(raw.get("default_tier"))
    if default_tier not in SENIORITY:
        raise ValueError(f"pool default_tier must be one of {SENIORITY}")
    limits = raw.get("max_open")
    if not isinstance(limits, dict):
        raise ValueError("pool max_open must map a seniority to a limit")
    max_open: dict[str, int] = {}
    for tier in SENIORITY:
        limit = _count(limits.get(tier))
        if limit is None:
            raise ValueError(f"pool max_open.{tier} must be a non-negative integer")
        max_open[tier] = limit
    return {"name": name, "default_tier": default_tier, "max_open": max_open}


def _availability(raw: Any) -> dict[str, bool]:
    if raw is None:
        return {}
    if not isinstance(raw, Mapping):
        raise ValueError("availability must map an identity to a boolean")
    out: dict[str, bool] = {}
    for key, value in raw.items():
        if not isinstance(key, str) or not isinstance(value, bool):
            raise ValueError("availability must map an identity to a boolean")
        out[key] = value
    return out


def _snapshot(metrics: Any, now: datetime | None) -> Row:
    blank: Row = {"schema": None, "generated_at": None, "age": None, "scores": {}}
    if metrics is None:
        return {"status": "missing", **blank}
    if not isinstance(metrics, dict):
        raise ValueError("metrics must be a snapshot object or None")
    schema = metrics.get("schema")
    if schema != SCORE_SCHEMA:
        return {"status": "schema_mismatch", **blank, "schema": schema}
    generated_at = metrics.get("generated_at")
    moment = _moment(generated_at)
    if moment is None:
        return {"status": "stale", **blank, "schema": schema}
    age = int((now - moment).total_seconds()) if now is not None else None
    if age is not None and age > SNAPSHOT_MAX_AGE.total_seconds():
        return {
            "status": "stale",
            **blank,
            "schema": schema,
            "generated_at": generated_at,
            "age": age,
        }
    scores = metrics.get("scores")
    if not isinstance(scores, dict):
        raise ValueError("snapshot scores must map pools to identities")
    return {
        "status": "ok",
        "schema": schema,
        "generated_at": generated_at,
        "age": age,
        "scores": scores,
    }


def _record(snapshot: Row, pool: str, identity: str) -> tuple[int, float | None]:
    """The (n, score) pair for one identity; a neutral score is None."""
    if snapshot["status"] != "ok":
        return 0, None
    pool_scores = snapshot["scores"].get(pool)
    if not isinstance(pool_scores, dict):
        return 0, None
    entry = pool_scores.get(identity)
    if not isinstance(entry, dict):
        return 0, None
    n = _count(entry.get("n"))
    if n is None:
        raise ValueError(
            f"score entry {pool}/{identity}: n must be a non-negative integer"
        )
    score = entry.get("score")
    if score is not None:
        if isinstance(score, bool) or not isinstance(score, (int, float)):
            raise ValueError(
                f"score entry {pool}/{identity}: score must be a number or null"
            )
        score = float(score)
        if not 0.0 <= score <= 1.0:
            raise ValueError(
                f"score entry {pool}/{identity}: score must be within [0, 1]"
            )
    if score is None or n < MIN_SAMPLES:
        return n, None
    return n, score


def _recent(member: Row) -> tuple[int, float]:
    moment = _moment(member["last_routed"])
    return (0, 0.0) if moment is None else (1, moment.timestamp())


def _candidate(
    member: Row,
    tier_rank: int,
    config: Row,
    available: Mapping[str, bool],
    snapshot: Row,
) -> Row:
    rank = SENIORITY_RANK[member["seniority"]]
    if rank < tier_rank:
        status, eligible = "below_tier", False
    elif member["open"] >= config["max_open"][member["seniority"]]:
        status, eligible = "over_max_open", False
    else:
        status, eligible = "candidate", True
    is_available = available.get(member["identity"], True)
    if eligible and not is_available:
        status = "unavailable"
    n, score = _record(snapshot, config["name"], member["identity"])
    return {
        "identity": member["identity"],
        "seniority": member["seniority"],
        "open": member["open"],
        "available": is_available,
        "eligible": eligible,
        "status": status,
        "n": n,
        "score": score,
        "decile": None if score is None else math.floor(score * DECILES),
        "last_routed": member["last_routed"],
    }


def _rank(contenders: list[Row], snapshot: Row) -> tuple[list[Row], bool, list[str]]:
    """Order the eligible, available candidates; report how the score was used."""
    groups: dict[tuple[int, int], list[Row]] = {}
    for candidate in contenders:
        key = (SENIORITY_RANK[candidate["seniority"]], candidate["open"])
        groups.setdefault(key, []).append(candidate)
    ordered: list[Row] = []
    applied = False
    skipped: set[str] = set()
    for key in sorted(groups):
        group = groups[key]
        fresh = snapshot["status"] == "ok" and all(
            c["score"] is not None for c in group
        )
        if len(group) >= 2 and fresh:
            applied = True
            group.sort(key=lambda c: (-c["decile"], _recent(c), c["identity"]))
        else:
            if len(group) >= 2:
                reason = (
                    "neutral_member"
                    if snapshot["status"] == "ok"
                    else SNAPSHOT_REASON[snapshot["status"]]
                )
                skipped.add(reason)
            group.sort(key=lambda c: (_recent(c), c["identity"]))
        ordered.extend(group)
    return ordered, applied, sorted(skipped)


def select(  # noqa: PLR0913 -- the five R3 inputs are the design contract; `now` is the evaluation instant
    ticket: Any,
    members: Any,
    availability: Any,
    metrics: Any,
    pool: Any,
    *,
    now: datetime | None = None,
) -> Row:
    """Rank the pool's members for one ticket and explain the choice.

    `ticket` is the routing request; its `tier` label wins over the pool's
    `default_tier`. `members` are the pool's members with their `seniority`,
    `open` ticket count and `last_routed` timestamp. `availability` maps an
    identity to whether it is available, defaulting to available. `metrics` is
    the `campo-identity-score/1` snapshot, or None. `now` is the instant the
    snapshot's age is measured against; without it staleness is not judged.
    """
    config = _pool(pool)
    roster = _members(members)
    snapshot = _snapshot(metrics, now)
    available = _availability(availability)

    ticket_tier = ticket.get("tier") if isinstance(ticket, dict) else None
    tier = _text(ticket_tier) or config["default_tier"]
    if tier not in SENIORITY:
        raise ValueError(f"ticket tier must be one of {SENIORITY}")
    tier_rank = SENIORITY_RANK[tier]

    candidates = [
        _candidate(member, tier_rank, config, available, snapshot) for member in roster
    ]
    eligible = [c for c in candidates if c["eligible"]]
    contenders = [c for c in eligible if c["available"]]
    ordered, applied, skipped = _rank(contenders, snapshot)

    if not roster:
        reason = "no_members"
    elif not eligible:
        reason = "no_eligible_member"
    elif not contenders:
        reason = "no_available_member"
    else:
        reason = "selected"

    return {
        "schema": SCHEMA,
        "pool": config["name"],
        "tier": tier,
        "selected": ordered[0]["identity"] if ordered else None,
        "reason": reason,
        "snapshot": {
            "status": snapshot["status"],
            "schema": snapshot["schema"],
            "generated_at": snapshot["generated_at"],
            "age_seconds": snapshot["age"],
        },
        "track_record": {"applied": applied, "skip_reasons": skipped},
        "ranking": [c["identity"] for c in ordered],
        "candidates": sorted(candidates, key=lambda c: c["identity"]),
    }
