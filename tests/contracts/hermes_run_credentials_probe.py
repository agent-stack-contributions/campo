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

# Hang guard (s) for the cancel waits; measure on a loaded worker before changing.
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
        return SimpleNamespace(profile_id="default"), None, {"target_session_id": "s"}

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


def _codex_ensure(ctx: SimpleNamespace, bound: bool) -> dict[str, Any]:
    closed: list[Any] = []
    created: list[dict[str, Any]] = []
    agent = SimpleNamespace(
        _codex_session=object(),
        _codex_session_prompt="same",
        _codex_session_model_provider="p",
        session_cwd=str(ctx.source),
    )

    def fake_close(target: Any) -> None:
        closed.append(target._codex_session)
        target._codex_session = None

    def fake_session(**kw: Any) -> object:
        created.append(kw)
        return object()

    def call() -> None:
        if bound:
            ctx.credentials.bind_admission(ctx.marked)
        rt = ctx.runtime
        with (
            patch.object(rt, "_codex_developer_instructions", return_value="same"),
            patch.object(ctx.runtime, "_codex_model_provider", return_value="p"),
            patch.object(ctx.runtime, "_close_codex_session", fake_close),
            patch.object(
                ctx.runtime, "_stored_codex_thread_id", return_value="stored-thread"
            ),
            patch.object(ctx.runtime, "_codex_wire_model", return_value="fake-model"),
            patch.object(
                ctx.runtime, "make_codex_app_server_event_bridge", return_value=None
            ),
            patch.object(ctx.session_mod, "CodexAppServerSession", fake_session),
        ):
            ctx.runtime._ensure_codex_session(agent, [])

    copy_context().run(call)
    return {
        "closed": len(closed),
        "recreated": len(created),
        "resume_thread_id": created[0]["resume_thread_id"] if created else None,
    }


def _codex_close_on_exit(
    runtime: Any, credentials: Any, marked: dict[str, Any]
) -> dict[str, Any]:
    closed: list[Any] = []
    agent = SimpleNamespace(_codex_session=object(), _codex_session_prompt="p")

    def fake_close(target: Any) -> None:
        closed.append(target._codex_session)
        target._codex_session = None

    def boom(_target: Any) -> None:
        raise RuntimeError("boom")

    wrapped = runtime._close_run_bound_codex(boom)

    def call() -> None:
        credentials.bind_admission(marked)
        with patch.object(runtime, "_close_codex_session", fake_close):
            wrapped(agent)

    return {
        "decorated": hasattr(runtime.run_codex_app_server_turn, "__wrapped__"),
        "error": refusal(lambda: copy_context().run(call)),
        "closed": len(closed),
        "prompt_after": agent._codex_session_prompt,
    }


def _codex_spawn(
    app_server: Any, credentials: Any, marked: dict[str, Any], bound: bool
) -> dict[str, Any]:
    captured: dict[str, Any] = {}

    class FakeProc:
        pid, stdin, stdout, stderr = 12345, None, None, None

    class FakeThread:
        def __init__(self, **_kwargs: Any) -> None:
            pass

        start = lambda self: None  # noqa: E731

    def fake_popen(cmd: list[str], **kwargs: Any) -> FakeProc:
        captured["cmd"], captured["env"] = list(cmd), dict(kwargs["env"])
        return FakeProc()

    def call() -> None:
        if bound:
            credentials.bind_admission(marked)
        with (
            patch.object(app_server.subprocess, "Popen", fake_popen),
            patch.object(app_server.threading, "Thread", FakeThread),
        ):
            app_server.CodexAppServerClient(
                codex_bin="codex",
                env={
                    "PAPERCLIP_API_KEY": "profile-dummy",
                    "PAPERCLIP_TASK_ID": "stale",
                },
            )

    copy_context().run(call)
    return {
        "env": child_names(captured["env"]),
        "snapshot_disabled": "features.shell_snapshot=false" in captured["cmd"],
    }


def codex_checks(source: Path, credentials: Any) -> dict[str, Any]:
    """Verify Codex session rotation, spawn env overrides, snapshot suppression, and close."""
    runtime = importlib.import_module("agent.codex_runtime")
    app_server = importlib.import_module("agent.transports.codex_app_server")
    session_mod = importlib.import_module("agent.transports.codex_app_server_session")
    assert Path(str(runtime.__file__)).resolve().is_relative_to(source)
    assert Path(str(app_server.__file__)).resolve().is_relative_to(source)
    credentials.hold(
        "run_codex", credentials.parse({"run_id": "pc-run", "token": "token-dummy"})
    )
    marked = {
        "request_id": "run_codex",
        "payload": {"api_turn_v1": {credentials.REQUIRED_KEY: True}},
    }
    try:
        ctx = SimpleNamespace(
            source=source,
            runtime=runtime,
            session_mod=session_mod,
            credentials=credentials,
            marked=marked,
        )
        return {
            "ensure_unbound": _codex_ensure(ctx, False),
            "ensure_bound": _codex_ensure(ctx, True),
            "close_on_exit": _codex_close_on_exit(runtime, credentials, marked),
            "spawn_unbound": _codex_spawn(app_server, credentials, marked, False),
            "spawn_bound": _codex_spawn(app_server, credentials, marked, True),
        }
    finally:
        credentials.discard("run_codex")


def _make_req(key: str, payload: dict[str, Any]) -> SimpleNamespace:
    async def read_body() -> dict[str, Any]:
        return payload

    return SimpleNamespace(
        headers={"Authorization": "Bearer server-dummy", "Idempotency-Key": key},
        json=read_body,
        get=lambda _name, default=None: default,
    )


async def refusal_checks(
    source: Path, adapter: Any, api: Any, runs: Any, credentials: Any
) -> dict[str, Any]:
    """Verify non-local terminal, managed worker, missing authority, and live Bot Chat skip."""
    terminal = importlib.import_module("tools.terminal_tool")
    ingress = importlib.import_module("gateway.session_ingress")
    managed = importlib.import_module("gateway.session_managed_worker")
    policy_mod = importlib.import_module("gateway.session_policy")
    assert Path(str(ingress.__file__)).resolve().is_relative_to(source)

    marked = {
        "admission_id": "adm-1",
        "request_id": "run_refuse",
        "payload": {"api_turn_v1": {credentials.REQUIRED_KEY: True}},
    }
    credentials.hold(
        "run_refuse", credentials.parse({"run_id": "pc-run", "token": "token-dummy"})
    )
    with patch.object(terminal, "_get_env_config", return_value={"env_type": "docker"}):
        non_local = refusal(lambda: credentials.bind_admission(marked))
    credentials.discard("run_refuse")

    notes = importlib.import_module("gateway.session_completion_notes")

    async def no_note(*_a: Any) -> None:
        return None

    authority = SimpleNamespace(
        runner=None, sessions={"s": SimpleNamespace(source="api")}
    )
    with (
        patch.object(notes, "note_if_unviewed", no_note),
        patch.object(policy_mod, "policy_for_source", return_value=None),
        patch.object(managed, "managed_policy", return_value=object()),
    ):
        try:
            await ingress.execute_admission(
                authority, SimpleNamespace(session_id="s"), marked
            )
            managed_err = None
        except Exception as exc:
            managed_err = str(exc)

    saved_runner = adapter.gateway_runner
    adapter.gateway_runner = SimpleNamespace(session_authority=None)
    try:
        reply = await runs._handle_runs(
            adapter,
            _make_req(
                "no-auth",
                {"input": "go", "run_credentials": {"run_id": "pc-1", "token": "tok"}},
            ),
            _api_server=api,
        )
        missing_auth = {"http": reply.status, "body": json.loads(reply.text)}
    finally:
        adapter.gateway_runner = saved_runner

    bot_calls: list[str] = []

    async def fake_bot(sid: str, *_a: Any) -> None:
        bot_calls.append(sid)

    async def same(_a: Any, sid: str) -> str:
        return sid

    async def empty(_sid: str) -> list[Any]:
        return []

    with (
        patch.object(adapter, "_admit_to_live_bot_chat", fake_bot),
        patch.object(runs, "_resolve_live_session_id", same),
        patch.object(adapter, "_conversation_history_for_session", empty),
    ):
        r1 = await runs._handle_runs(
            adapter,
            _make_req(
                "bot-with",
                {
                    "input": "go",
                    "session_id": "bot-chat",
                    "run_credentials": {"run_id": "pc-1", "token": "tok"},
                },
            ),
            _api_server=api,
        )
        c1 = len(bot_calls)
        r2 = await runs._handle_runs(
            adapter,
            _make_req("bot-without", {"input": "go", "session_id": "bot-chat"}),
            _api_server=api,
        )
        c2 = len(bot_calls)
    return {
        "non_local_terminal": non_local,
        "managed_worker": managed_err,
        "missing_authority": missing_auth,
        "bot_chat_with_creds": {"http": int(r1.status), "calls": c1},
        "bot_chat_without_creds": {"http": int(r2.status), "calls": c2},
    }


async def admissions(source: Path) -> tuple[dict[str, Any], dict[str, Any]]:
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
        reply = await runs._handle_runs(adapter, _make_req(key, body), _api_server=api)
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
        return result, await refusal_checks(source, adapter, api, runs, credentials)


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
    post: Any, case: str, one: dict[str, str], state: SimpleNamespace
) -> dict[str, Any]:
    """Fail admission, then repeat the request: the work must be admitted only once."""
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

    # Managed overlay copies hermes_cli/ but symlinks libexec/, tripping root check.
    pm_env = importlib.import_module("pm.environments")
    with patch.object(pm_env, "payload_command_dir", return_value=None):

        def turn() -> None:
            credentials.bind_admission(marked)
            result["foreground"] = child_names(local._make_run_env(profile))
            result["background"] = child_names(
                registry.ProcessRegistry._spawn_env(profile)
            )
            environment = object.__new__(local.LocalEnvironment)
            environment._snapshot_passthrough_names = set()
            excluded = set(environment._snapshot_excluded_passthrough_names())
            result["not_saved"] = sorted(set(credentials.ENV_NAMES) - excluded)

        copy_context().run(turn)
        result["outside"] = child_names(local._make_run_env(profile))
    # A run's final state and every refusal go through this function.
    owner = type("Owner", (), {"_release_run_owner_if_forgotten": lambda *_: None})()
    runs._forget_run(owner, "run_a")
    result["forgotten"] = refusal(lambda: credentials.bind_admission(marked))
    result["codex"] = codex_checks(source, credentials)
    return result


def main() -> None:
    source = Path(sys.argv[1]).resolve()
    sys.path.insert(0, str(source))
    result = run(source)
    result["admissions"], result["refusals"] = asyncio.run(admissions(source))
    print(json.dumps(result))


if __name__ == "__main__":
    main()
