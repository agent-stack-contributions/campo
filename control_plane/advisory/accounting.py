"""Compare exported thread counters with Hermes and Paperclip for each wake."""

from typing import Any

Row = dict[str, Any]
TOKEN_KEYS = {
    "input": "inputTokens",
    "cached": "cachedInputTokens",
    "output": "outputTokens",
}
FIELDS = ("uncached", "cached", "generated", "reasoning")
SOURCES = ("native", "gateway", "ledger")
_ADVANCE_GROUPS: dict[str, tuple[tuple[str, ...], ...]] = {
    "codex": (
        ("input_tokens", "cached_input_tokens"),
        ("output_tokens",),
        ("reasoning_output_tokens",),
    ),
    "claude": (
        ("input_tokens", "cache_creation_input_tokens"),
        ("cache_read_input_tokens",),
        ("output_tokens",),
        ("reasoning_tokens",),
    ),
}
_LEDGER_KEYS = (
    "inputTokens",
    "cachedInputTokens",
    "outputTokens",
    "reasoningTokens",
)
_SOURCE_KEYS: dict[str, tuple[str, ...]] = {
    "claude": (
        "input_tokens",
        "cache_read_input_tokens",
        "cache_creation_input_tokens",
        "output_tokens",
        "reasoning_tokens",
    ),
    "codex": (
        "input_tokens",
        "cached_input_tokens",
        "output_tokens",
        "reasoning_output_tokens",
    ),
    "gateway": (
        "input_tokens",
        "cache_read_tokens",
        "output_tokens",
        "reasoning_tokens",
    ),
}


def _count(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def run_tokens(run: Row) -> dict[str, int] | None:
    """Measured token counts of one run, or None when it reported none.

    Reads usageJson first, then the run's own columns. A missing count is left
    out, never filled with 0.
    """
    usage = run.get("usageJson")
    usage = usage if isinstance(usage, dict) else {}
    found = {}
    for name, key in TOKEN_KEYS.items():
        count = _count(usage.get(key))
        if count is None:
            count = _count(run.get(key))
        if count is not None:
            found[name] = count
    return found or None


def unique_runs(runs: list[Row]) -> list[Row]:
    seen: dict[str, Row] = {}
    result = []
    for run in runs:
        key = run.get("id")
        if isinstance(key, str) and key.strip():
            if key in seen:
                if seen[key] != run:
                    raise ValueError("conflicting copies of a run")
                continue
            seen[key] = run
        result.append(run)
    return result


def _object(value: Any) -> Row:
    return value if isinstance(value, dict) else {}


def _has_corrupt_counters(raw: Any, source: str) -> bool:
    """True when a present counters object is malformed or holds bad counts."""
    if raw is None:
        return False
    if not isinstance(raw, dict):
        return True
    return any(
        key in raw and raw[key] is not None and _count(raw[key]) is None
        for key in _SOURCE_KEYS[source]
    )


def _snapshot_corrupt(raw: Any) -> bool:
    """True when a present native snapshot or its counters are malformed."""
    if raw is None:
        return False
    if not isinstance(raw, dict):
        return True
    counters = raw.get("counters")
    if counters is not None and not isinstance(counters, dict):
        return True
    provider = raw.get("provider")
    return provider in ("claude", "codex") and _has_corrupt_counters(counters, provider)


def _has_corrupt_ledger(run: Row) -> bool:
    """True when usageJson is malformed or any present ledger count is invalid."""
    usage = run.get("usageJson")
    if usage is not None and not isinstance(usage, dict):
        return True
    sources = (run, usage) if isinstance(usage, dict) else (run,)
    return any(
        key in mapping and mapping[key] is not None and _count(mapping[key]) is None
        for mapping in sources
        for key in _LEDGER_KEYS
    )


def _difference(end: int | None, start: int | None) -> int | None:
    return None if start is None or end is None else end - start


def _normalize(raw: Row, source: str) -> Row:
    # Upstream contracts (see docs/advisory.md):
    # - Claude reports uncached input_tokens separately from
    #   cache_creation_input_tokens and cache_read_input_tokens; add writes to
    #   uncached input and never default omitted writes to 0 (missing writes
    #   must stay None so guesses cannot look like matched counts).
    # - Codex and the Hermes /v1/runs gateway include cache reads inside
    #   input_tokens, so subtract cached reads to get uncached input.
    # - Reasoning keys differ: Codex uses reasoning_output_tokens while Claude
    #   and Hermes use reasoning_tokens.
    # If an upstream changes inclusive vs. exclusive input counting or renames
    # a key, matching totals silently flip to mismatch/incomplete. Check
    # tests/test_advisory_accounting.py and current provider payloads first.
    prompt = _count(raw.get("input_tokens"))
    if source == "claude":
        cached = _count(raw.get("cache_read_input_tokens"))
        writes = _count(raw.get("cache_creation_input_tokens"))
        uncached = None if prompt is None or writes is None else prompt + writes
    else:
        cached = _count(
            raw.get("cached_input_tokens" if source == "codex" else "cache_read_tokens")
        )
        uncached = _difference(prompt, cached)
    return {
        "uncached": uncached,
        "cached": cached,
        "generated": _count(raw.get("output_tokens")),
        "reasoning": _count(
            raw.get(
                "reasoning_output_tokens" if source == "codex" else "reasoning_tokens"
            )
        ),
    }


def _change(before: Row, after: Row) -> tuple[Row, bool]:
    provider = before["provider"]
    before_raw, after_raw = before.get("counters"), after.get("counters")
    corrupt = _has_corrupt_counters(before_raw, provider) or _has_corrupt_counters(
        after_raw, provider
    )
    left, right = _object(before_raw), _object(after_raw)
    # Claude combines two independent counters. A rise can hide a reset.
    raw = [
        _difference(_count(right.get(k)), _count(left.get(k)))
        for k in ("input_tokens", "cache_creation_input_tokens")
    ]
    start, end = _normalize(left, provider), _normalize(right, provider)
    delta = {k: _difference(end[k], start[k]) for k in FIELDS}
    invalid = corrupt or any(
        n is not None and n < 0
        for n in (*raw, *start.values(), *end.values(), *delta.values())
    )
    return delta, invalid


Threads = dict[tuple[str, str], Row]


def _merge_endpoint(
    provider: str, last: Row | None, before: Row, after: Row
) -> Row | None:
    """Advance only counter groups present and verified in both snapshots."""
    before_c = _object(before.get("counters"))
    after_c = _object(after.get("counters"))
    merged = dict(_object(last.get("counters"))) if last else {}
    advanced = False
    for group in _ADVANCE_GROUPS[provider]:
        if all(
            _count(before_c.get(k)) is not None and _count(after_c.get(k)) is not None
            for k in group
        ):
            for k in group:
                merged[k] = after_c[k]
            advanced = True
    return {**after, "counters": merged} if advanced else last


def _native_boundary(last: Row, before: Row, after: Row) -> tuple[Row, bool]:
    change, overlap = _change(last, before)
    after_change, after_overlap = _change(last, after)
    is_overlap = overlap or after_overlap
    boundary: Row = {}
    if is_overlap or any(change.values()):
        boundary = {
            "previousRunId": last["runId"],
            "status": "overlap" if is_overlap else "gap",
            "change": after_change if after_overlap and not overlap else change,
        }
    return boundary, is_overlap


def _native(run: Row, previous: Threads) -> tuple[Row, bool, Row]:
    before_raw, after_raw = run.get("nativeBefore"), run.get("nativeAfter")
    if _snapshot_corrupt(before_raw) or _snapshot_corrupt(after_raw):
        return {}, True, {}
    before, after = _object(before_raw), _object(after_raw)
    if not before or not after:
        return {}, False, {}
    provider = before.get("provider")
    if (
        provider not in ("claude", "codex")
        or not isinstance(run.get("id"), str)
        or not run["id"].strip()
        or not isinstance(before.get("threadId"), str)
        or not before["threadId"].strip()
        or any(before.get(k) != after.get(k) for k in ("threadId", "provider", "runId"))
        or before.get("runId") != run["id"]
        or not _object(before.get("counters"))
        or not _object(after.get("counters"))
    ):
        return {}, True, {}
    delta, invalid = _change(before, after)
    if invalid:
        return {}, True, {}
    key = (provider, before["threadId"])
    last = previous.get(key)
    boundary: Row = {}
    if last:
        boundary, is_overlap = _native_boundary(last, before, after)
        if is_overlap:
            # Keep the last accepted endpoint. Never sum this window twice.
            return {}, True, boundary
    merged_endpoint = _merge_endpoint(provider, last, before, after)
    if merged_endpoint is not None:
        previous[key] = merged_endpoint
    return delta, False, boundary


def _compare(values: Row, invalid: bool) -> str:
    known = {n for n in values.values() if n is not None}
    if invalid or any(n < 0 for n in known):
        return "incomparable"
    if len(known) > 1:
        return "mismatch"
    return "incomplete" if None in values.values() else "matched"


def _wake(run: Row, previous: Threads) -> Row:
    # Paperclip ledger rows already separate inputTokens and cachedInputTokens
    # (see docs/advisory.md), unlike Codex and Hermes /v1/runs gateway receipts
    # normalized above; reasoning uses reasoningTokens on the ledger. Verify
    # live Paperclip, Hermes, Codex, and Claude payloads before changing these
    # mappings or tests/test_advisory_accounting.py.
    native, invalid, boundary = _native(run, previous)
    gateway_raw = run.get("gateway")
    gateway_corrupt = _has_corrupt_counters(gateway_raw, "gateway")
    gateway = (
        dict.fromkeys(FIELDS)
        if gateway_corrupt
        else _normalize(_object(gateway_raw), "gateway")
    )
    if gateway_corrupt:
        invalid = True
    if _has_corrupt_ledger(run):
        invalid = True
        ledger: dict[str, int] = {}
        reasoning: int | None = None
    else:
        ledger = run_tokens(run) or {}
        reasoning = _count(_object(run.get("usageJson")).get("reasoningTokens"))
        if reasoning is None:
            reasoning = _count(run.get("reasoningTokens"))
    if gateway["uncached"] is not None and gateway["uncached"] < 0:
        gateway = dict.fromkeys(FIELDS)
        invalid = True
    phase = run.get("phase")
    result: Row = {
        "runId": run.get("id") if isinstance(run.get("id"), str) else None,
        "phase": phase
        if phase in ("coordination", "execution", "review")
        else "unknown",
    }
    if boundary:
        result["boundary"] = boundary
    for field, key in zip(
        FIELDS, ("input", "cached", "output", "reasoning"), strict=True
    ):
        values = {
            "native": native.get(field),
            "gateway": gateway[field],
            "ledger": reasoning if field == "reasoning" else ledger.get(key),
        }
        status = _compare(values, invalid)
        if status == "matched" and boundary:
            status = "incomplete"
        result[field] = {**values, "status": status}
    return result


def accounting(runs: list[Row]) -> Row:
    previous: Threads = {}
    rows = [_wake(run, previous) for run in runs]
    coverage = {
        field: {
            state: sum(row[field]["status"] == state for row in rows)
            for state in ("matched", "incomplete", "incomparable", "mismatch")
        }
        for field in FIELDS
    }
    reporting = {
        field: {
            source: sum(row[field][source] is not None for row in rows)
            for source in SOURCES
        }
        for field in FIELDS
    }
    phases: Row = {}
    for row in rows:
        group = phases.setdefault(row["phase"], {"runs": 0})
        group["runs"] += 1
        for field in FIELDS:
            totals = group.setdefault(field, dict.fromkeys(SOURCES))
            for source in SOURCES:
                n = _count(row[field][source])
                if n is not None:
                    totals[source] = (totals[source] or 0) + n
    return {
        "runs": rows,
        "coverage": coverage,
        "reporting": reporting,
        "phases": phases,
    }
