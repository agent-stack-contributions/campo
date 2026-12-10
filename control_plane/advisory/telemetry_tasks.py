"""Task-level review and follow-up measurements for delivery telemetry."""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from control_plane.advisory.identity import rounds_to_approval
from control_plane.advisory.trace import VERDICT_STATES, Row, _moment, _rows, _text

# 7-day and 14-day post-completion follow-up windows: 7 days captures immediate
# regressions surfaced during the next sprint/deploy cycle, while 14 days
# captures slower integration defects without stretching the observation window
# so far that recent deliveries drop out of the denominator. Update
# `tests/test_advisory_telemetry.py` and `docs/advisory.md` if changed.
WINDOWS = (7, 14)


@dataclass(frozen=True)
class Task:
    completed: bool
    rounds: int | None
    catches: int | None
    fixes: dict[int, bool]


def _timestamp(row: Row, key: str) -> datetime | None:
    if row.get(key) is None:
        return None
    result = _moment(row[key])
    if result is None:
        raise ValueError(f"{key} needs a timestamp with offset")
    return result.astimezone(UTC)


def _verdicts(
    bundle: Row, as_of: datetime, merged: datetime | None
) -> list[Row] | None:
    reviews = _rows(bundle, "reviews")
    if reviews is None:
        return None
    verdicts = []
    for review in reviews:
        state = _text(review.get("state"))
        if state == "CHANGES_REQUESTED":
            state = "REQUEST_CHANGES"
        if state not in VERDICT_STATES:
            continue
        when = _timestamp(review, "submitted_at")
        if when is None:
            return None  # Cannot order verdicts or establish the merge boundary.
        if when <= as_of and (merged is None or when < merged):
            verdicts.append((when, review | {"state": state}))
    return [review for _, review in sorted(verdicts, key=lambda verdict: verdict[0])]


def _catch_count(reviews: list[Row], roster: set[str]) -> int | None:
    count = 0
    for review in reviews:
        if review["state"] != "REQUEST_CHANGES":
            continue
        user = review.get("user")
        login = _text(user.get("login")) if isinstance(user, dict) else None
        if login is None:
            return None
        count += login.casefold() in roster
    return count


def _review_metrics(bundle: Row, as_of: datetime) -> tuple[int | None, int | None]:
    merged = _timestamp(bundle, "merged_at")
    verdicts = _verdicts(bundle, as_of, merged)
    roster = bundle.get("agent_reviewers")
    if roster is not None and (
        not isinstance(roster, list) or not all(_text(login) for login in roster)
    ):
        raise ValueError("agent_reviewers must list Forgejo logins")
    if verdicts is None:
        return None, None
    rounds, _ = rounds_to_approval(verdicts)
    catches = None
    if merged is not None and merged <= as_of and roster is not None:
        catches = _catch_count(verdicts, {login.casefold() for login in roster})
    return rounds if isinstance(rounds, int) else None, catches


def _followups(
    bundle: Row, completed: datetime | None, as_of: datetime
) -> dict[int, bool]:
    fixes = _rows(bundle, "follow_up_fixes")
    observed = _timestamp(bundle, "follow_ups_observed_through")
    if fixes is None or observed is None or completed is None:
        return {}
    dates = [_timestamp(fix, "createdAt") for fix in fixes]
    if None in dates:
        return {}
    return {
        days: any(completed < when <= cutoff for when in dates if when is not None)
        for days in WINDOWS
        if (cutoff := completed + timedelta(days=days)) <= min(as_of, observed)
    }


def parse_task(issue: Row, bundle: Row, as_of: datetime) -> Task:
    completed_at = _timestamp(issue, "completedAt")
    status = _text(issue.get("status"))
    completed = status == "done" or (status is None and completed_at is not None)
    completed = completed and (completed_at is None or completed_at <= as_of)
    rounds, catches = _review_metrics(bundle, as_of)
    fixes = _followups(bundle, completed_at if completed else None, as_of)
    return Task(completed, rounds, catches, fixes)
