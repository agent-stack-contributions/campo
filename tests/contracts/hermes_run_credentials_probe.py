"""Exercise the patched per-run credential paths without a server or a provider."""

import asyncio
import importlib
import json
import sys
import threading
from contextvars import copy_context
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

# Seconds. A hang guard on the two waits of the cancellation cases; both return as
# soon as their event happens. If the lookup's wait expired before the cancel landed,
# the lookup would finish first and the case would no longer cancel during it. Run
# both cancellation cases on a loaded worker before changing it.
STALL_LIMIT = 10


def child_names(env: dict[str, str]) -> dict[str, str | None]:
    names = ("PAPERCLIP_RUN_ID", "PAPERCLIP_TASK_ID", "PAPERCLIP_API_KEY")
    return {name: env.get(name) for name in names}


def refusal(call: Any) -> str | None:
    try:
        call()
    except Exception as exc:
        return str(exc)
    return None


def fake_authority(
    admitted: list[str],
    fault: dict[str, bool],
    stalled: threading.Event,
    release: threading.Event,
) -> tuple[Any, Any]:
    """Stand in for the admission write and its lookup, with the faults under test."""

    async def admit(_adapter: Any, **kwargs: Any) -> Any:
        admitted.append(kwargs["active_run_id"])
        if fault.get("stall_admission"):
            stalled.set()
            await asyncio.Event().wait()
        if fault:
            raise OSError("write failed")
        row = {"target_session_id": "session"}
        return SimpleNamespace(profile_id="default"), None, row

    def lookup(_adapter: Any, run_id: str) -> Any:
        if fault.get("stall_lookup"):
            stalled.set()
            release.wait(STALL_LIMIT)
        if fault.get("lookup"):
            raise OSError("read failed")
        if fault.get("committed") and run_id in admitted:
            return SimpleNamespace(profile_id="default"), {"target_session_id": "s"}
        return None

    return admit, lookup


async def admissions(source: Path) -> dict[str, Any]:
    """Drive POST /v1/runs with the real handler and retry store; fake the authority."""
    credentials = importlib.import_module("gateway.run_credentials")
    api = importlib.import_module("gateway.platforms.api_server")
    runs = importlib.import_module("gateway.platforms.api_server_runs")
    store = importlib.import_module("gateway.platforms.api_server_run_idempotency")
    turns = importlib.import_module("gateway.session_api_turn")
    authority = importlib.import_module("gateway.platforms.api_server_authority_runs")
    config = importlib.import_module("gateway.config")
    assert Path(str(runs.__file__)).resolve().is_relative_to(source)

    adapter = api.APIServerAdapter(config.PlatformConfig(extra={"key": "server-dummy"}))
    adapter._run_idempotency_store = store.RunIdempotencyStore(":memory:")
    adapter.gateway_runner = SimpleNamespace(session_authority=object())
    admitted: list[str] = []
    fault: dict[str, bool] = {}
    stalled, release = threading.Event(), threading.Event()

    admit, lookup = fake_authority(admitted, fault, stalled, release)

    async def execute(*_args: Any, **_kwargs: Any) -> None:
        return None

    async def post(key: str, value: dict[str, str] | None) -> dict[str, Any]:
        body: dict[str, Any] = {"input": "go"}
        if value is not None:
            body["run_credentials"] = dict(value)

        async def read() -> dict[str, Any]:
            return body

        headers = {"Authorization": "Bearer server-dummy", "Idempotency-Key": key}
        request = SimpleNamespace(
            headers=headers, json=read, get=lambda _name, default=None: default
        )
        reply = await runs._handle_runs(adapter, request, _api_server=api)
        return {"http": reply.status, **json.loads(reply.text)}

    with (
        patch.object(turns, "admit_api_turn_async", admit),
        patch.object(authority, "run_admission", lookup),
        patch.object(authority, "run_projection", lambda *_: None),
        patch.object(runs, "_execute_run", execute),
    ):
        result = await cases(post, fault, admitted, credentials)
        state = SimpleNamespace(
            fault=fault,
            admitted=admitted,
            credentials=credentials,
            stalled=stalled,
            release=release,
        )
        for case in ("admission", "lookup"):
            result[f"cancel_{case}"] = await cancelled(post, case, state)
        return result


async def cancelled(post: Any, case: str, state: SimpleNamespace) -> dict[str, Any]:
    """Cancel a request while the admission or its lookup waits, then retry it."""
    state.credentials._pending.clear()
    state.fault.clear()
    state.fault[f"stall_{case}"] = True
    state.stalled.clear()
    state.release.clear()
    before = len(state.admitted)
    one = {"run_id": "pc-1", "token": "token-one"}
    task = asyncio.create_task(post(f"cancel-{case}", one))
    assert await asyncio.to_thread(state.stalled.wait, STALL_LIMIT)
    task.cancel()
    ended = (await asyncio.gather(task, return_exceptions=True))[0]
    state.release.set()
    state.fault.clear()
    return {
        "raised": isinstance(ended, asyncio.CancelledError),
        "held": len(state.credentials._pending),
        "retry": await post(f"cancel-{case}", one),
        "admissions": len(state.admitted) - before,
        "first_run": state.admitted[before],
    }


async def cases(
    post: Any, fault: dict[str, bool], admitted: list[str], credentials: Any
) -> dict[str, Any]:
    """Run the retry cases, then the two failed admissions."""
    one = {"run_id": "pc-1", "task_id": "task-1", "token": "token-one"}
    result = await retries(post, one)
    credentials._pending.clear()
    state = SimpleNamespace(fault=fault, admitted=admitted, credentials=credentials)
    for case in ("unknown", "committed"):
        result.update(await faulted(post, case, one, state))
    return result


async def faulted(
    post: Any,
    case: str,
    one: dict[str, str],
    state: SimpleNamespace,
) -> dict[str, Any]:
    """Fail admission, then repeat the request: the work must be admitted only once.

    "unknown" also fails the lookup that would say whether the row was committed.
    "committed" finds the row, as after a failed media write.
    """
    fault, admitted = state.fault, state.admitted
    fault.clear()
    fault["lookup" if case == "unknown" else "committed"] = True
    before = len(admitted)
    first = await post(case, one)
    held = list(state.credentials._pending)
    if case == "unknown":
        fault.clear()
    return {
        case: first,
        f"{case}_held": held == admitted[-1:] if held else False,
        f"{case}_retry": await post(case, one),
        f"{case}_admissions": len(admitted) - before,
    }


async def retries(post: Any, one: dict[str, str]) -> dict[str, Any]:
    """Reuse one Idempotency-Key with the same and with a different run identity."""
    changes: dict[str, dict[str, str] | None] = {
        "first": one,
        "exact": one,
        "new_token": {**one, "token": "token-two"},
        "other_run": {**one, "run_id": "pc-2"},
        "other_task": {**one, "task_id": "task-2"},
        "dropped": None,
    }
    result = {case: await post("a", value) for case, value in changes.items()}
    result["bare"] = await post("b", None)
    result["added"] = await post("b", one)
    return result


def run(source: Path) -> dict[str, Any]:
    credentials = importlib.import_module("gateway.run_credentials")
    assert Path(str(credentials.__file__)).resolve().is_relative_to(source)
    local = importlib.import_module("tools.environments.local")
    registry = importlib.import_module("tools.process_registry")
    api = importlib.import_module("gateway.platforms.api_server")
    runs = importlib.import_module("gateway.platforms.api_server_runs")

    profile = {"PAPERCLIP_API_KEY": "profile-dummy", "PAPERCLIP_TASK_ID": "stale"}
    marked = {
        "request_id": "run_a",
        "payload": {"api_turn_v1": {credentials.REQUIRED_KEY: True}},
    }
    result: dict[str, Any] = {
        "advertised": api._STATIC_FEATURE_FLAGS.get("run_credentials"),
        "bad": refusal(lambda: credentials.parse({"run_id": "r", "token": "a b"})),
        "lost": refusal(lambda: credentials.bind_admission(marked)),
    }
    credentials.hold(
        "run_a", credentials.parse({"run_id": "pc-run", "token": "token-dummy"})
    )

    def turn() -> None:
        credentials.bind_admission(marked)
        result["foreground"] = child_names(local._make_run_env(profile))
        result["background"] = child_names(registry.ProcessRegistry._spawn_env(profile))
        environment = object.__new__(local.LocalEnvironment)
        environment._snapshot_passthrough_names = set()
        result["not_saved"] = sorted(
            set(credentials.ENV_NAMES)
            - set(environment._snapshot_excluded_passthrough_names())
        )

    copy_context().run(turn)
    result["outside"] = child_names(local._make_run_env(profile))
    # A run's final state and every refusal go through this function.
    owner = type("Owner", (), {"_release_run_owner_if_forgotten": lambda *_: None})()
    runs._forget_run(owner, "run_a")
    result["forgotten"] = refusal(lambda: credentials.bind_admission(marked))
    return result


def main() -> None:
    source = Path(sys.argv[1]).resolve()
    sys.path.insert(0, str(source))
    result = run(source)
    result["admissions"] = asyncio.run(admissions(source))
    print(json.dumps(result))


if __name__ == "__main__":
    main()
