"""Run outcomes, measured tokens and exact reported dollar amounts."""

from dataclasses import dataclass
from decimal import Decimal, localcontext
from typing import Any

from control_plane.advisory.trace import TOKEN_KEYS, Row, _cost, run_tokens

BILLING_MODES = ("api", "local_metered", "subscription", "unknown")
# Upstream Paperclip/Hermes heartbeat-run status and errorCode strings that
# denote a timeout (covering both snake/kebab/compact variants emitted by
# Paperclip runs and Hermes dispatch). If an upstream runner adds a new timeout
# token, runs with that token will be counted as generic failures or unknown
# until added here and covered in `tests/test_advisory_telemetry.py`.
TIMEOUTS = ("timed_out", "timedout", "timed-out", "timeout")
MAX_COST_DIGITS = 128


@dataclass(frozen=True)
class Run:
    outcome: str
    billing: str
    cost: Decimal | None
    tokens: dict[str, int]


def _outcome(raw: Row) -> str:
    status = raw.get("status")
    if raw.get("timedOut") is True or status in TIMEOUTS:
        return "timed_out"
    if status == "failed" and raw.get("errorCode") in TIMEOUTS:
        return "timed_out"
    if status in ("succeeded", "failed", "cancelled", "queued", "running", "pending"):
        return str(status)
    return "unknown"


def _amount(value: Any) -> Decimal | None:
    amount = _cost(str(value) if isinstance(value, Decimal) else value)
    if amount is not None and (
        abs(int(amount.as_tuple().exponent)) > MAX_COST_DIGITS
        or len(amount.as_tuple().digits) > MAX_COST_DIGITS
    ):
        raise ValueError("costUsd precision exceeded")
    return amount


def _local_metered(raw: Row) -> bool:
    """True when a run reports local metered power cost from the local meter.

    Local marginal USD (electricity + incremental hardware wear) is kept
    separate from cloud API spend so the scorecard never conflates the two.
    A run is local metered when it is explicitly tagged, or when its
    costDetails/cost_details (top-level or under usageJson) carries the local
    meter `power_source` marker.
    """
    usage = raw.get("usageJson")
    sources = (raw, usage) if isinstance(usage, dict) else (raw,)
    for src in sources:
        if (
            src.get("billingMode") == "local_metered"
            or src.get("billingType") == "local_metered"
        ):
            return True
        details = src.get("costDetails")
        if not isinstance(details, dict):
            details = src.get("cost_details")
        # Contract with `control_plane/local_meter/pricing.py`
        # (`CostBreakdown.to_usage_fields`), which writes `power_source` inside
        # `usage.cost_details`. If the local meter renames or drops this key
        # without tagging `billingMode`/`billingType = "local_metered"`, local
        # runs silently misclassify into `api` (when `costUsd` is present) or
        # `unknown`; update this check and `tests/test_advisory_scorecard.py`
        # together with the local meter schema.
        if isinstance(details, dict) and "power_source" in details:
            return True
    return False


def parse_run(raw: Row) -> Run:
    """Use explicit billing evidence; unpriced runs never become API spend."""
    amount = _amount(raw.get("costUsd"))
    mode, status = raw.get("billingMode"), raw.get("costStatus")
    if mode == "subscription" or status == "unpriced":
        billing = "subscription"
    elif _local_metered(raw):
        billing = "local_metered"
    elif mode == "api" or status == "priced" or amount is not None:
        billing = "api"
    else:
        billing = "unknown"
    return Run(_outcome(raw), billing, amount, run_tokens(raw) or {})


def _exact_total(amounts: list[Decimal]) -> str | None:
    if not amounts:
        return None
    scale = min(0, min(int(amount.as_tuple().exponent) for amount in amounts))
    # Align to the smallest exponent, leaving enough digits for carry from every run.
    with localcontext() as context:
        context.prec = max(1, max(a.adjusted() for a in amounts) - scale + 1) + len(
            str(len(amounts))
        )
        return format(sum(amounts, Decimal(0)), "f")


def _usage_summary(runs: list[Run]) -> Row:
    amounts = [run.cost for run in runs if run.cost is not None]
    tokens = {
        name: [r.tokens[name] for r in runs if name in r.tokens] for name in TOKEN_KEYS
    }
    return {
        "runs": len(runs),
        "runs_reporting_cost": len(amounts),
        "cost_usd": _exact_total(amounts),
        "tokens": {
            name: sum(values) if values else None for name, values in tokens.items()
        },
        "runs_reporting_tokens": {name: len(values) for name, values in tokens.items()},
    }


def summarize_runs(runs: list[Run]) -> Row:
    failed = sum(run.outcome == "failed" for run in runs)
    timed_out = sum(run.outcome == "timed_out" for run in runs)
    return {
        "runs_total": len(runs),
        "runs_failed": failed,
        "runs_timed_out": timed_out,
        "runs_unknown_outcome": sum(run.outcome == "unknown" for run in runs),
        "failure_or_timeout_rate": (failed + timed_out) / len(runs) if runs else None,
        "billing": {
            mode: _usage_summary([r for r in runs if r.billing == mode])
            for mode in BILLING_MODES
        },
    }
