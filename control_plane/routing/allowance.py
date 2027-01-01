"""Compare account allowances for available peers of the same seniority."""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from control_plane.routing import limits, readings
from control_plane.routing.readings import Row, timestamp


@dataclass(frozen=True)
class Pace:
    windows: frozenset[str]
    value: float
    low: bool
    detail: str


def measure(
    rows: list[Row], config: Row, now: datetime, failure: datetime | None
) -> Pace:
    values: dict[str, float] = {}
    details = []
    low = False
    stale = False
    for row in rows:
        window = row["window"]
        spec = config["windows"][window]
        observed = timestamp(row["observed_at"])
        reset = timestamp(row["resets_at"])
        age = (now - observed).total_seconds() / 60
        if reset <= now:
            details.append(f"{window} expired")
            continue
        if failure and observed < failure:
            details.append(f"{window} before limit failure")
            continue
        if age > spec["max_age_minutes"]:
            stale = True
            details.append(f"{window} stale")
            continue
        # Freeze pace at observation. The last 5% caps the multiplier at 20 so
        # a tiny balance cannot win just before reset. A lower floor rewards
        # last-minute readings more; retest pace near reset.
        share = (reset - observed).total_seconds() / (60 * spec["length_minutes"])
        values[window] = row["remaining"] / 100 / max(0.05, share)
        low |= row["remaining"] < config["review_reserve_percent"]
        details.append(f"{window} {values[window]:.2f} ({age:.0f} min old, manual)")
    return Pace(
        frozenset() if stale else frozenset(values),
        min(values.values(), default=0),
        low,
        ", ".join(details) or "missing",
    )


@dataclass(frozen=True)
class Preference:
    groups: dict[str, str]
    paces: dict[str, Pace]
    margin: float
    reviewer_pool: str
    error: str = ""

    def compare(self, names: set[str]) -> tuple[set[str], str]:
        measured = {name: self.paces[name] for name in names if name in self.paces}
        if self.error:
            return set(), self.error
        if len(names) < 2:
            return set(), "only one group"
        if any(not p.windows for p in measured.values()):
            return set(), "incomplete readings"
        if len({p.windows for p in measured.values()}) > 1:
            return set(), "different windows"
        # An unlimited peer has no measured pace, so treat the best peer as
        # unbounded (without inf * 0 = nan when margin is 1) and mark any
        # below-pace limited peer constrained even above review reserve.
        unbounded = len(measured) < len(names)
        threshold = max((p.value for p in measured.values()), default=0) * (
            1 - self.margin
        )
        low = {
            g
            for g, p in measured.items()
            if p.low or (p.value < 1 and (unbounded or p.value < threshold))
        }
        return low, "applied; constrained: " + (", ".join(sorted(low)) or "none")

    def rank(self, pool: str, contenders: list[Row]) -> str:
        lines = ["Allowance is a preference, not a reservation."]
        for rank in sorted({c["seniority"] for c in contenders}):
            peers = [c for c in contenders if c["seniority"] == rank]
            names = {self.groups[c["identity"]] for c in peers}
            low, reason = self.compare(names)
            if pool == self.reviewer_pool:
                low, reason = set(), "reviewer pool"
            for peer in peers:
                peer["constrained"] = self.groups[peer["identity"]] in low
            lines.append(f"{rank}: {reason}.")
            for name in sorted(names):
                pace = self.paces.get(name)
                detail = pace.detail if pace else "unlimited"
                lines.append(f"{name} pace: {detail}.")
        return " ".join(lines)


def read(  # noqa: PLR0913 -- staged file and pass evidence
    agents: dict[str, str],
    path: Path,
    routing: Mapping[str, Any],
    now: datetime,
    facts: Any,
    reviewer_pool: str,
) -> Preference:
    config = routing["allowance"]
    identities = {
        member["metadata"]["campoIdentity"]: agents[str(member["id"])]
        for members in facts.members.values()
        for member in members
        if str(member["id"]) in agents
    }
    failures: dict[str, datetime] = {}
    for run in facts.runs:
        group = agents.get(str(run.get("agentId")))
        ended = limits.moment(run.get("finishedAt"))
        if group and ended and limits.classify_run(run):
            failures[group] = max(ended, failures.get(group, ended))
    data: dict[tuple[str, str], Row] = {}
    error = ""
    try:
        data = readings.load(path.with_name(readings.FILE), dict(routing), now)
    except FileNotFoundError:
        error = "missing readings file"
    except OSError:
        error = "unreadable readings file"
    except (ValueError, TypeError, OverflowError, RecursionError):
        error = "corrupt readings file"
    paces = {
        g: measure(
            [v for (name, _), v in data.items() if g == name],
            config,
            now,
            failures.get(g),
        )
        for g in set(agents.values()) - set(config["unlimited_groups"])
    }
    return Preference(identities, paces, config["margin"], reviewer_pool, error)


def attach(  # noqa: PLR0913 -- staged file and pass evidence
    facts: Any,
    groups: dict[str, str],
    routing_path: Path | None,
    routing: Mapping[str, Any],
    now: datetime,
    reviewer_pool: str,
) -> None:
    """Attach allowance preference to `facts.context` when enabled."""
    if routing_path and routing.get("allowance"):
        facts.context.preference = read(
            groups, routing_path, routing, now, facts, reviewer_pool
        )
