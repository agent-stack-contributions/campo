"""Derive scoreable deliveries from sanitized, linked PR evidence bundles."""

from datetime import datetime, timedelta

from control_plane.advisory.report import check_context
from control_plane.advisory.trace import (
    Row,
    _rows,
    _text,
    measured_tokens,
    reported_cost,
)
from control_plane.identity_score import timestamp
from control_plane.review_wake import states

LANDED = ("merged", "landed_elsewhere")
DRAFT_PREFIX = ("WIP:", "[WIP]")
MERGER = "campo-merge"


def _dated(
    rows: list[Row] | None, key: str, as_of: datetime
) -> list[tuple[datetime, Row]]:
    found = []
    for row in rows or []:
        when = timestamp(row.get(key))
        if when is None:
            raise ValueError(f"invalid evidence timestamp: {key}")
        if when <= as_of:
            found.append((when, row))
    return found


def _context(bundle: Row, side: str, as_of: datetime) -> str:
    statuses = bundle.get("statuses") or {}
    rows = _dated(_rows(statuses, side), "at", as_of)
    observed = check_context([dict(row, at=at) for at, row in rows], states.CHECK)
    return str(observed["state"])


def check_regression(bundle: Row, as_of: datetime) -> tuple[bool | None, str | None]:
    head = _context(bundle, "head", as_of)
    if head == "success":
        return False, None
    if head == "pending":
        return None, "head_pending"
    if head not in states.CHECK_BAD:
        return None, "head_unknown"
    base = _context(bundle, "merge_base", as_of)
    if base == "success":
        return True, None
    return None, "baseline_failing" if base in states.CHECK_BAD else "base_unknown"


def _verdicts(bundle: Row, author: str, as_of: datetime) -> list[tuple[datetime, Row]]:
    rows = [
        r for r in _rows(bundle, "reviews") or [] if r.get("state") in states.VERDICTS
    ]
    return sorted(
        (
            (at, r)
            for at, r in _dated(rows, "submitted_at", as_of)
            if states.independent(states.author(r), author, MERGER)
        ),
        key=lambda pair: (pair[0], pair[1].get("id", 0)),
    )


def _first_pass(verdicts: list[tuple[datetime, Row]]) -> bool | None:
    return verdicts[0][1]["state"] == "APPROVED" if verdicts else None


def _clean(
    outcome: str, first_pass: bool | None, regression: bool | None
) -> bool | None:
    if outcome == "abandoned" or first_pass is False or regression is True:
        return False
    return first_pass


def _labels(bundle: Row, prefix: str) -> str | None:
    labels = bundle.get("labels") or []
    names = {label[len(prefix) :] for label in labels if label.startswith(prefix)}
    if len(names) > 1:
        raise ValueError("ambiguous delivery labels")
    return next(iter(names), None)


def _outcome(bundle: Row, pull: Row, as_of: datetime) -> tuple[str, datetime | None]:
    merged = pull.get("merged")
    if not isinstance(merged, bool):
        raise ValueError("missing PR merge state")
    raw_final = pull.get("merged_at" if merged else "closed_at")
    if raw_final is None and not merged and pull.get("state") == "open":
        return "open", None
    final = timestamp(raw_final)
    if final is None:
        raise ValueError("missing or invalid PR finalization time")
    if final > as_of:
        return "open", None
    if merged:
        return "merged", final
    if str(pull.get("title") or "").startswith(DRAFT_PREFIX):
        return "not_delivery", final
    issue = bundle.get("issue")
    issue_status = issue.get("status") if isinstance(issue, dict) else None
    if (issue_status or bundle.get("issue_status")) == "done":
        return "landed_elsewhere", final
    return "abandoned", final


def _complete_run_metrics(bundle: Row, agent: str, as_of: datetime) -> Row:
    if not bundle.get("issue"):
        return {"tokens": None, "cost_usd": None}
    author_runs = [
        row for row in _rows(bundle, "runs") or [] if row.get("agentId") == agent
    ]
    runs = [r for _, r in _dated(author_runs, "createdAt", as_of)]
    tokens, cost = measured_tokens(runs), reported_cost(runs)
    return {
        "tokens": tokens if runs and tokens["runs_reporting"] == len(runs) else None,
        "cost_usd": cost["usd"]
        if runs and cost["runs_reporting"] == len(runs)
        else None,
    }


def _review_telemetry(
    bundle: Row, verdicts: list[tuple[datetime, Row]], cutoff: datetime
) -> Row:
    changes = [at for at, row in verdicts if row["state"] == "REQUEST_CHANGES"]
    heads = _rows(bundle, "head_pushes")
    pushes = [pushed for pushed, _ in _dated(heads, "at", cutoff) if pushed < cutoff]
    has_reviews = bundle.get("reviews") is not None
    return {
        "rounds_to_approval": next(
            (
                i
                for i, (_, review) in enumerate(verdicts, 1)
                if review["state"] == "APPROVED"
            ),
            None,
        ),
        "review_iterations": len(verdicts) if has_reviews else None,
        "agent_catches": sum(any(pushed > at for pushed in pushes) for at in changes)
        if heads is not None and has_reviews
        else None,
    }


def _followup_telemetry(bundle: Row, final: datetime, as_of: datetime) -> Row:
    followups = _rows(bundle, "followups")
    dated = _dated(followups, "created_at", as_of)
    defects = _rows(bundle, "owner_catches")
    catches = _dated(defects, "created_at", as_of)
    return {
        "rework_7d": _window_count(dated, followups, final, as_of, 7),
        # Reverts and other reworks share the same explicit follow-up marker.
        "rework_14d": _window_count(dated, followups, final, as_of, 14),
        "owner_caught": _window_count(catches, defects, final, as_of, 14, owner=True),
        "attention_minutes": None,
    }


def _window_count(  # noqa: PLR0913 -- evidence, coverage and window are distinct
    rows: list[tuple[datetime, Row]],
    source: list[Row] | None,
    final: datetime,
    as_of: datetime,
    days: int,
    *,
    owner: bool = False,
) -> int | str | None:
    end = final + timedelta(days=days)
    if as_of < end:
        return "window_open"
    if source is None:
        return None
    return sum(at <= end and (owner or final < at) for at, _ in rows)


def _attribution(bundle: Row, agent: str) -> Row:
    meta = (bundle.get("agents") or {}).get(agent) or {}
    role = _labels(bundle, "pool:")
    model = _text(meta.get("campoModel"))
    return {
        "identity": _text(meta.get("campoIdentity")),
        "role": role or _text(meta.get("campoRole")),
        "model": model or "unknown",
        "tier": _labels(bundle, "tier:") or bundle.get("default_tier") or "unknown",
        "seniority": _text(meta.get("campoSeniority")),
        "flags": (["role_inferred"] if role is None else [])
        + (["model_unverified"] if model is None else []),
    }


def delivery(bundle: Row, as_of: datetime) -> Row | None:
    """One record per PR; the score producer consumes only attribution and clean."""
    pull = bundle["pull"]
    created = timestamp(pull.get("created_at"))
    if created is None:
        raise ValueError("missing PR creation time")
    if created > as_of:
        return None
    number = pull.get("number")
    if type(number) is not int or number < 1:
        raise ValueError("invalid PR number")
    record: Row = {"pr": number}
    author = states.author(pull)
    agent = states.agent_of(author)
    if not agent:
        return record | {"unattributed": "author_not_agent"}
    attribution = _attribution(bundle, agent)
    if not attribution["identity"] or not attribution["role"]:
        return record | {"unattributed": "missing_identity_or_role"}
    outcome, final = _outcome(bundle, pull, as_of)
    record |= attribution | {
        "outcome": outcome,
        "t_final": final.isoformat() if final else None,
    }
    if final is None or outcome == "not_delivery":
        return record
    verdicts = _verdicts(bundle, author, final)
    first_pass = _first_pass(verdicts)
    regression, reason = check_regression(bundle, as_of)
    return record | {
        "first_pass": first_pass,
        "check_regression": regression,
        "check_regression_reason": reason,
        "clean": _clean(outcome, first_pass, regression),
        **_complete_run_metrics(bundle, agent, as_of),
        "telemetry": _review_telemetry(bundle, verdicts, final)
        | (_followup_telemetry(bundle, final, as_of) if outcome in LANDED else {}),
    }
