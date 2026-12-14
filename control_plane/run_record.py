"""Build issue-document metadata; LiteLLM, not this record, owns spend."""

import json
import re
from collections.abc import Iterable
from dataclasses import asdict, dataclass
from decimal import Decimal, InvalidOperation, localcontext
from fractions import Fraction
from functools import lru_cache
from hashlib import sha256
from pathlib import Path
from typing import Any, Literal

from jsonschema import Draft202012Validator
from jsonschema.protocols import Validator

_SCHEMA = Path(__file__).resolve().parents[1] / "config/schemas/run-record.schema.json"
_COST = re.compile(r"[0-9]+(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?", re.ASCII)


@dataclass(frozen=True, kw_only=True)
class Provenance:
    uses_llm: bool
    definition_sha256: str
    definition_version: str
    input_sha256: str
    output_sha256: str | None


@dataclass(frozen=True, kw_only=True)
class HostedTool:
    name: str
    kind: Literal["http", "cli"]
    key_alias: str | None  # The configured public label, not a credential.
    model: str | None = None
    cli_version: str | None = None
    endpoint_version: str | None = None


@dataclass(frozen=True, kw_only=True)
class Attempt:
    """One observed request, including retries and requests refused at the gateway."""

    litellm_call_id: str | None = None
    response_cost: str | None = None  # Value of x-litellm-response-cost.
    rate_limit_429: bool = False
    budget_refused: bool = False


def hash_bytes(payload: bytes) -> str:
    """Hash the exact bytes delivered, without normalizing them."""
    return sha256(payload).hexdigest()


def hash_json(value: Any) -> str:
    """Hash JSON with sorted object keys, compact separators and ASCII escapes."""
    try:
        data = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError, OverflowError):
        raise ValueError("Not a finite JSON value") from None
    return hash_bytes(data.encode("ascii"))


@lru_cache(maxsize=1)
def _validator() -> Draft202012Validator:
    schema = json.loads(_SCHEMA.read_text(encoding="utf-8"))
    Draft202012Validator.check_schema(schema)
    return Draft202012Validator(schema)


def _check_shape(validator: Validator, data: dict[str, Any]) -> None:
    try:
        json.dumps(data, allow_nan=False)
    except (TypeError, ValueError, OverflowError):
        raise ValueError("Run record must contain finite JSON values") from None
    if not validator.is_valid(data):
        # JSON Schema diagnostics can include the rejected value, even a raw key.
        raise ValueError("Run record does not match the schema")


def _check_gateway(gateway: dict[str, Any]) -> None:
    count = gateway["request_count"]
    if len(gateway["litellm_call_ids"]) > count or any(
        total > count for total in gateway["refusals"].values()
    ):
        raise ValueError("Call IDs or refusal counts exceed requests")
    if count == 0 and Decimal(gateway["response_cost_usd"]) != 0:
        raise ValueError("A gateway cost requires at least one request")


def validate_run_record(record: dict[str, Any]) -> None:
    """Reject invalid records without echoing any record values."""
    _check_shape(_validator(), record)
    if "gateway" in record:
        _check_gateway(record["gateway"])


def _response_cost(header: str | None) -> Decimal:
    if header is None:
        return Decimal(0)
    if not isinstance(header, str) or len(header) > 128 or not _COST.fullmatch(header):
        raise ValueError("Invalid gateway response cost")
    try:
        amount = Decimal(header)
    except InvalidOperation:
        raise ValueError("Invalid gateway response cost") from None
    exponent = amount.as_tuple().exponent
    if (
        not isinstance(exponent, int)
        or not -100 <= exponent <= 100
        or amount.adjusted() > 100
    ):
        raise ValueError("Gateway response cost is outside supported precision")
    return amount


def build_gateway(
    tool: HostedTool, provenance: Provenance, attempts: Iterable[Attempt]
) -> dict[str, Any]:
    """Build a gateway block from observed usage, without reading any secrets."""
    ids: list[str] = []
    count = rate_limits = budget_refusals = 0
    cost = Decimal(0)
    with localcontext(prec=201) as context:
        for attempt in attempts:
            count += 1
            context.prec = 201 + len(str(count))
            cost += _response_cost(attempt.response_cost)
            if attempt.litellm_call_id is not None:
                ids.append(attempt.litellm_call_id)
            rate_limits += attempt.rate_limit_429
            budget_refusals += attempt.budget_refused
    gateway = {
        "tool_name": tool.name,
        "kind": tool.kind,
        "key_alias": tool.key_alias,
        **asdict(provenance),
        "litellm_call_ids": ids,
        "request_count": count,
        "response_cost_usd": format(cost, "f"),
        "refusals": {"rate_limit_429": rate_limits, "budget": budget_refusals},
    }
    for key in ("model", "cli_version", "endpoint_version"):
        if (pin := getattr(tool, key)) is not None:
            gateway[key] = pin
    _check_shape(_validator().evolve(schema={"$ref": "#/$defs/gateway"}), gateway)
    _check_gateway(gateway)
    return gateway


def build_run_record(
    step: Provenance | dict[str, Any],
    *,
    output_path: str | None,
    replay: dict[str, Any],
    environment: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a v1 record unless the caller supplies v2 environment metadata."""
    record = {"schema_version": 1, "output_path": output_path, "replay": replay}
    if environment is not None:
        record.update(schema_version=2, environment=environment)
    if isinstance(step, Provenance):
        record["provenance"] = asdict(step)
    else:
        record["gateway"] = step
    validate_run_record(record)
    return record


def _step(record: dict[str, Any]) -> dict[str, Any]:
    step: dict[str, Any] = (
        record["gateway"] if "gateway" in record else record["provenance"]
    )
    return step


def _replay_identity(record: dict[str, Any]) -> tuple[Any, ...]:
    step = _step(record)
    fields = (
        "uses_llm",
        "definition_sha256",
        "definition_version",
        "input_sha256",
        "kind",
        "tool_name",
        "model",
        "cli_version",
        "endpoint_version",
    )
    environment = record.get("environment", {})
    # Job and run IDs and elapsed times describe one execution, not its inputs.
    return (
        *(step.get(key) for key in fields),
        *(environment.get(key) for key in ("commit", "lock_sha256", "command")),
    )


def _within_tolerance(expected: dict[str, Any], actual: dict[str, Any]) -> bool:
    if expected["value"] is None or actual["value"] is None:
        return False
    # Compare decimal JSON values exactly, including the tolerance boundary.
    delta = abs(Fraction(str(expected["value"])) - Fraction(str(actual["value"])))
    return delta <= Fraction(str(expected["abs_tolerance"]))


def compare_replay(original: dict[str, Any], replayed: dict[str, Any]) -> bool:
    """Compare like-for-like runs. Only the original sets the tolerances."""
    validate_run_record(original)
    validate_run_record(replayed)
    if _replay_identity(original) != _replay_identity(replayed):
        return False
    baseline, candidate = original["replay"], replayed["replay"]
    if baseline["mode"] != candidate["mode"]:
        return False
    if baseline["mode"] == "exact":
        expected = _step(original)["output_sha256"]
        return expected is not None and expected == _step(replayed)["output_sha256"]
    metrics, results = baseline["metrics"], candidate["metrics"]
    return metrics.keys() == results.keys() and all(
        _within_tolerance(metric, results[name]) for name, metric in metrics.items()
    )
