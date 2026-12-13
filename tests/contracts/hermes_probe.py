"""Run the patched Hermes producer without a server or a model provider."""

import asyncio
import importlib
import json
import sys
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch


def deny_network(event: str, _args: tuple[object, ...]) -> None:
    """Block outbound I/O before loading the upstream packages."""
    # The event loop needs a local socket pair, not a connection or a listener.
    if event in {
        "socket.connect",
        "socket.bind",
        "socket.sendto",
        "socket.sendmsg",
        "socket.getaddrinfo",
        "socket.gethostbyname",
        "socket.gethostbyaddr",
    }:
        raise AssertionError(f"Network access is not allowed: {event}")


class Agent:
    """Stand in for provider calls; Hermes still builds the real usage block."""

    provider = "anthropic"
    model = "served-model"
    session_prompt_tokens = 1_000
    session_completion_tokens = 100
    session_cache_read_tokens = 500
    session_cache_write_tokens = 250
    session_estimated_cost_usd = 1.0
    session_cost_status = "estimated"
    session_cost_source = "provider"

    def run_conversation(self, _message: str, **_kwargs: Any) -> dict[str, Any]:
        """Move cumulative counters as each turn settles."""
        prompt, output, reads, writes, dollars = self.delta
        self.session_prompt_tokens += prompt
        self.session_completion_tokens += output
        self.session_cache_read_tokens += reads
        self.session_cache_write_tokens += writes
        self.session_estimated_cost_usd += dollars
        return self.outcome.copy()

    def __init__(self) -> None:
        self.delta = (0, 0, 0, 0, 0.0)
        self.outcome: dict[str, Any] = {}


def turn(agent: Agent, api: Any, source: Path) -> tuple[dict[str, Any], dict[str, Any]]:
    """Run the real capture block with the two per-turn context variables set."""
    turns = importlib.import_module("gateway.run_turn_runner")
    api_turn = importlib.import_module("gateway.session_api_turn")
    results = importlib.import_module("gateway.session_results")
    onboarding = importlib.import_module("gateway.session_onboarding")
    assert turns.__file__ is not None
    assert Path(turns.__file__).resolve().is_relative_to(source)
    approval = importlib.import_module("gateway.run_turn_runner_approval_transport")
    captured: dict[str, Any] = {}
    runner = SimpleNamespace(
        _native_image_run_message=lambda: "example request",
        _approval_owner=None,
        _ctx=SimpleNamespace(
            session_key="contract-session",
            session_id="session",
            title_user_message=None,
            persist_user_display_kind=None,
            persist_user_display_metadata=None,
            moa_config=None,
            inbound_message_id=None,
            mute_notification_reply=False,
            reply_expected=False,
        ),
    )
    # No onboarding or live gateway is needed to exercise a normal turn.
    capture_token = results.execution_result.set(captured)
    api_token = api_turn.api_execution.set({"adapter": api, "settings": {}})
    try:
        with (
            patch.object(onboarding, "arm_onboarding_turn", return_value=None),
            patch.object(
                approval, "approval_transport", return_value=lambda *_args: None
            ),
        ):
            result = turns.TurnRunner._run_conversation_with_approval(
                runner, agent, [], None, None, None
            )
    finally:
        api_turn.api_execution.reset(api_token)
        results.execution_result.reset(capture_token)
    return result, captured["usage"]


async def poll_run(agent: Agent, source: Path) -> dict[str, Any]:
    """Drive the real HTTP result path with in-memory run state and no sockets."""
    api = importlib.import_module("gateway.platforms.api_server")
    runs = importlib.import_module("gateway.platforms.api_server_runs")
    assert api.__file__ is not None
    assert Path(api.__file__).resolve().is_relative_to(source)
    adapter = object.__new__(api.APIServerAdapter)
    accepted = runs._accepted_response("run-contract", "queued", None, replayed=False)
    states = ["queued"]
    record = json.loads(accepted.text)

    def record_status(_run_id: str, status: str, **fields: Any) -> None:
        states.append(status)
        record.update(status=status, **fields)

    async def observe(*_args: Any, **_kwargs: Any) -> Any:
        return turn(agent, adapter, source)

    # Replace storage, auth and turn admission only. Keep the executor's wire
    # mapping, error rendering, runtime cleanup and poll handler under test.
    adapter._set_run_status = record_status
    adapter._check_run_auth = lambda *_args, **_kwargs: None
    adapter._request_owns_run = lambda _request, run_id: run_id == record["run_id"]
    adapter._durable_run_status = lambda *_args: record
    adapter._make_run_event_callback = lambda *_args: lambda *_fields: None
    adapter._record_api_metrics = lambda *_args: None
    adapter._release_run_owner_if_forgotten = lambda *_args: None
    adapter._active_run_agents = {}
    adapter._active_run_tasks = {}
    adapter._run_approval_sessions = {}
    adapter._stopping_run_ids = set()
    adapter._shutdown_interrupted_run_ids = set()
    launch = SimpleNamespace(
        run_id=record["run_id"],
        admission=object(),
        agent_kwargs={},
        approval_session_key="contract-session",
        put_event=lambda _event: None,
    )
    session = importlib.import_module("gateway.session_api_turn")
    with (
        patch.object(session, "observe_api_turn", observe),
        patch.object(session, "observe_api_controls", return_value=nullcontext()),
    ):
        await runs._execute_run(adapter, launch, _api_server=api)
    reply, missing = [
        await runs._handle_get_run(
            adapter, SimpleNamespace(match_info={"run_id": run_id}), _api_server=api
        )
        for run_id in (record["run_id"], "missing")
    ]
    return {
        "admission": accepted.status,
        "states": states,
        "http": reply.status,
        "body": json.loads(reply.text),
        "missing_http": missing.status,
        "missing_body": json.loads(missing.text),
    }


async def examples(source: Path) -> dict[str, Any]:
    """Reuse the same session so reporting totals instead of deltas fails."""
    agent = Agent()
    cases = (
        ("priced", (120, 17, 40, 30, 0.125), {"final_response": "first reply"}),
        ("continued", (60, 9, 10, 5, 0.0625), {"final_response": "second reply"}),
        ("unpriced", (14, 3, 0, 0, 0.0), {"final_response": "third reply"}),
        ("failed", (0, 0, 0, 0, 0.0), {"failed": True, "error": "provider refused"}),
        ("cancelled", (0, 0, 0, 0, 0.0), {"interrupted": True}),
    )
    replies = {}
    for name, agent.delta, agent.outcome in cases:
        replies[name] = await poll_run(agent, source)
    return replies


def main() -> None:
    """Run in Hermes's Python, apart from the check environment's Python."""
    source = Path(sys.argv[1]).resolve()
    sys.path.insert(0, str(source))
    sys.addaudithook(deny_network)
    print(json.dumps(asyncio.run(examples(source))))


if __name__ == "__main__":
    main()
