"""Hermes plugin: a tool-free completion route for the Campo roundtable moderator.

Hermes `POST /v1/chat/completions` always builds a full agent (persona, tool schemas)
and has no per-request opt-out. This route sends only the caller's messages to the
profile's active model through the Hermes plugin model facade (`ctx.llm`), so model
credentials stay in the Hermes profile.

Depends on `register_platform_handler("api_server", ...)`, `ctx.llm.acomplete` and the
private `adapter._check_auth` (the plugin interface offers no public check for the
gateway API key). Re-test all three before bumping `CAMPO_HERMES_MANAGED_IMAGE`.

Like the Hermes route, it ignores the request's `model`, `temperature` and
`max_tokens`: a token cap can starve a reasoning model of visible output.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

logger = logging.getLogger(__name__)

ROUTE = "/campo/v1/chat/completions"
# Two limits. TIMEOUT_SECONDS is the Hermes limit for each model attempt, and Hermes 0.23.3
# retries a timed-out attempt once. DEADLINE_SECONDS covers the whole call, so a slow model
# is not called a second time for an answer nobody can read. It stays below the 60 seconds
# the moderator client waits (`OpenAICompatModerator.timeout_seconds`), so that the client
# still gets the 502 and uses its round-robin fallback. Before changing any of these limits,
# run `pytest tests/test_moderator_plugin.py -k "deadline or gives_up_first"` and try a
# model that answers after the deadline through a real gateway.
TIMEOUT_SECONDS = 60.0
DEADLINE_SECONDS = 55.0
_ROLES = ("system", "user", "assistant")
# Own auxiliary task, so `auxiliary.campo_moderator.reasoning_effort` applies: the
# model facade takes no per-call reasoning setting.
TASK = "campo_moderator"


def _is_message(message: Any) -> bool:
    """Accept only text messages: the one caller, the moderator, sends nothing else."""
    return (
        isinstance(message, dict)
        and message.get("role") in _ROLES
        and isinstance(message.get("content"), str)
    )


def register(ctx: Any) -> None:
    """Add the completion route when the Hermes API server starts."""
    ctx.register_auxiliary_task(
        TASK,
        display_name="Campo moderator",
        description="Roundtable moderator decisions",
    )

    def wire(app: Any, adapter: Any) -> None:
        # Hermes ships aiohttp; Campo itself does not depend on it.
        from aiohttp import web  # type: ignore[import-not-found]  # pylint: disable=import-outside-toplevel

        async def complete(request: Any) -> Any:
            denied = adapter._check_auth(request)  # pylint: disable=protected-access
            if denied is not None:
                return denied
            try:
                body = await request.json()
                messages = body["messages"]
                if not (
                    isinstance(messages, list)
                    and messages
                    and all(_is_message(message) for message in messages)
                ):
                    raise ValueError("invalid messages")
            except (ValueError, KeyError, TypeError):
                return web.json_response(
                    {
                        "error": {
                            "message": "expected `messages`: a non-empty list of "
                            "system, user or assistant messages with text content"
                        }
                    },
                    status=400,
                )
            try:
                result = await asyncio.wait_for(
                    ctx.llm.acomplete(
                        messages,
                        task=TASK,
                        timeout=TIMEOUT_SECONDS,
                        purpose="campo-moderator",
                    ),
                    DEADLINE_SECONDS,
                )
            except Exception:  # any provider error; the caller falls back
                logger.exception("campo moderator completion failed")
                return web.json_response(
                    {"error": {"message": "model completion failed"}}, status=502
                )
            usage = result.usage
            return web.json_response(
                {
                    "object": "chat.completion",
                    "model": result.model,
                    "choices": [
                        {
                            "index": 0,
                            "message": {"role": "assistant", "content": result.text},
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": {
                        "prompt_tokens": usage.input_tokens,
                        "completion_tokens": usage.output_tokens,
                        "total_tokens": usage.total_tokens,
                    },
                }
            )

        app.router.add_post(ROUTE, complete)

    ctx.register_platform_handler("api_server", wire)
