"""Compare model-server context reports with the configured window."""

from typing import Any


def _positive_int(value: object) -> int | None:
    """Read a positive JSON integer without treating booleans as sizes."""
    return value if type(value) is int and value > 0 else None


def _props_contexts(props: dict[str, Any]) -> list[int]:
    """Read per-slot sizes from llama.cpp-style `/props` responses.

    Supported schemas (re-check against live server output before changing):
    - `slots[].n_ctx`: explicit per-slot window; never divided by slot count.
    - `default_generation_settings.n_ctx`: emitted by real llama.cpp
      `llama-server` (verified on Debian build 8681 with `-c 1024 -np 2`,
      returning `n_ctx: 512` alongside `total_slots: 2`); already per-slot,
      so it is never divided by `total_slots`.
    - top-level `n_ctx`: emitted by older builds/proxies as the total context
      pool across `n_parallel` slots; dividing by `n_parallel` yields the
      per-slot budget without double-dividing explicit slot reports.
    """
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
    defaults = props.get("default_generation_settings")
    if isinstance(defaults, dict):
        per_slot = _positive_int(defaults.get("n_ctx"))
        if per_slot is not None:
            return [per_slot]
    total = _positive_int(props.get("n_ctx"))
    if total is None:
        return []
    parallel = _positive_int(props.get("n_parallel"))
    return [total // parallel if parallel else total]


def _row_context(row: dict[str, Any]) -> int | None:
    """Read a request context from a `/v1/models` entry.

    OpenAI-compatible servers (vLLM, LiteLLM, llama.cpp proxies) may expose
    `n_ctx` or `context_length`. Only entries that explicitly include
    `n_parallel` represent a shared pool that must be divided per slot; plain
    `context_length` entries stay undivided. Re-check target server `/v1/models`
    output before changing division rules.
    """
    value = _positive_int(row.get("n_ctx"))
    if value is None:
        value = _positive_int(row.get("context_length"))
    if value is None:
        return None
    parallel = _positive_int(row.get("n_parallel"))
    return value // parallel if parallel else value


def _model_contexts(model_list: object, model_name: str) -> list[int]:
    """Read context sizes for the configured model from `/v1/models`."""
    if not model_name or not isinstance(model_list, dict):
        return []
    data = model_list.get("data")
    if not isinstance(data, list):
        return []
    contexts: list[int] = []
    for row in data:
        if isinstance(row, dict) and row.get("id") == model_name:
            value = _row_context(row)
            if value is not None:
                contexts.append(value)
    return contexts


def context_warning(
    model_list: object,
    props: dict[str, Any],
    context_window: int,
    *,
    model_name: str = "",
    local_server: bool = True,
) -> str | None:
    """Warn when a server reports too little context for the configured model.

    `/props` may report per-slot or total context; `/v1/models` is matched by
    `model_name` so unrelated smaller models never trigger false warnings.
    Missing fields are not failures.
    """
    if type(context_window) is not int or context_window <= 0:
        return None
    per_slot = _props_contexts(props) or _model_contexts(model_list, model_name)
    if not per_slot:
        return None
    smallest = min(per_slot)
    if smallest >= context_window:
        return None
    if local_server:
        return (
            f"reports {smallest:,} tokens per slot (n_ctx), smaller than the "
            f"configured context_window {context_window:,}. Increase the local "
            "model server's per-slot context (for llama.cpp, raise --ctx-size) "
            "or lower model.context_window; otherwise Hermes may compact too late."
        )
    return (
        f"reports {smallest:,} tokens per request, smaller than the configured "
        f"context_window {context_window:,}. Lower model.context_window or use "
        "a model endpoint with a larger context window; otherwise Hermes may "
        "compact too late."
    )
