"""Compare model-server context reports with the configured window."""

from typing import Any


def _positive_int(value: object) -> int | None:
    """Read a positive JSON integer without treating booleans as sizes."""
    return value if type(value) is int and value > 0 else None


def _props_contexts(props: dict[str, Any]) -> list[int]:
    """Read per-slot sizes from llama.cpp-style properties."""
    slots = props.get("slots")
    contexts: list[int] = []
    if isinstance(slots, list):
        for slot in slots:
            if isinstance(slot, dict):
                value = _positive_int(slot.get("n_ctx"))
                if value is not None:
                    contexts.append(value)
    if contexts:
        return contexts
    total = _positive_int(props.get("n_ctx"))
    if total is None:
        return []
    parallel = _positive_int(props.get("n_parallel"))
    return [total // parallel if parallel else total]


def _row_context(row: dict[str, Any]) -> int | None:
    """Read a request context from a `/v1/models` entry."""
    value = _positive_int(row.get("n_ctx"))
    if value is None:
        value = _positive_int(row.get("context_length"))
    if value is None:
        return None
    parallel = _positive_int(row.get("n_parallel"))
    return value // parallel if parallel else value


def _model_contexts(model_list: object) -> list[int]:
    """Read context sizes from model entries when `/props` has none."""
    if not isinstance(model_list, dict):
        return []
    data = model_list.get("data")
    if not isinstance(data, list):
        return []
    contexts: list[int] = []
    for row in data:
        if isinstance(row, dict):
            value = _row_context(row)
            if value is not None:
                contexts.append(value)
    return contexts


def context_warning(
    model_list: object, props: dict[str, Any], context_window: int
) -> str | None:
    """Warn when a server reports too little context for a concurrent slot.

    `/props` may report total context and slot count; `/v1/models` may report
    request context. Explicit slot values win. Missing fields are not failures.
    """
    if type(context_window) is not int or context_window <= 0:
        return None
    per_slot = _props_contexts(props) or _model_contexts(model_list)
    if not per_slot:
        return None
    smallest = min(per_slot)
    if smallest >= context_window:
        return None
    return (
        f"reports {smallest:,} tokens per slot (n_ctx), smaller than the configured "
        f"context_window {context_window:,}. Increase the local model server's "
        "per-slot context (for llama.cpp, raise --ctx-size) or lower "
        "model.context_window; otherwise Hermes may compact too late."
    )
