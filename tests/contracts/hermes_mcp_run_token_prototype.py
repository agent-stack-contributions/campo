"""Test-side prototype of the MCP hook that slice 2 of GH #334 has to patch in.

One MCP connection per run. A server with ``run_token`` set is not connected at gateway
start. When a run begins, it connects inside a registry scope of its own, every request on
that connection carries that run's token, and the connection closes when the run ends.
Hermes's own per-scope connection, tool and breaker ledgers then keep runs apart.

The ``shared`` mode leaves out the per-run marker header. It is the control which shows the
check can fail: Hermes then lends the first run's connection to the second.
"""

import functools
import sys
import uuid
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any

# These exist only in the pinned Hermes, not in this repository's environment.
import httpx2  # type: ignore[import-not-found]
from gateway import run_credentials  # type: ignore[import-not-found]
from run_agent import AIAgent  # type: ignore[import-not-found]
from tools import mcp_tool, mcp_tool_config, mcp_tool_handlers  # type: ignore[import-not-found]
from tools.mcp_tool_agent import refresh_agent_mcp_tools  # type: ignore[import-not-found]
from tools.mcp_tool_discovery import register_mcp_servers  # type: ignore[import-not-found]
from tools.mcp_tool_lifecycle import shutdown_mcp_servers  # type: ignore[import-not-found]
from tools.registry import registry, session_tool_scope  # type: ignore[import-not-found]

# Server setting that opts in. Hermes does not know it.
SETTING = "run_token"
# Tells two runs' configurations apart. Removed before a request leaves.
MARKER = "x-run-lease"


@dataclass
class Lease:
    token: str = field(repr=False)
    open: bool = True
    rejected: int | None = None


_leases: dict[str, Lease] = {}
# The server list of the run on this thread, token servers included.
_run_servers: ContextVar[dict[str, Any] | None] = ContextVar(
    "mcp_run_servers", default=None
)


def _without(headers: dict[str, str], *names: str) -> dict[str, str]:
    return {k: v for k, v in headers.items() if k.lower() not in names}


class RunTokenAuth(httpx2.Auth):  # type: ignore[misc]
    """Belongs to one connection, so to one run."""

    def __init__(self, lease: Lease | None) -> None:
        self.lease = lease

    def auth_flow(self, request: httpx2.Request) -> Any:
        request.headers.pop("authorization", None)
        request.headers.pop(MARKER, None)
        lease = self.lease
        if lease is None or not lease.open:
            raise RuntimeError("this run has ended; nothing was sent")
        request.headers["Authorization"] = f"Bearer {lease.token}"
        response = yield request
        if response.status_code in (401, 403):
            lease.rejected = response.status_code


def _rejected(name: str, lease: Lease) -> RuntimeError:
    return RuntimeError(
        f"MCP server '{name}' rejected this run's token "
        f"(HTTP {lease.rejected}); it has expired or was revoked"
    )


_load = mcp_tool_config._load_mcp_config
_configured_auth = mcp_tool.MCPServerTask._build_oauth_auth
_preflight = mcp_tool.MCPServerTask._preflight_content_type
_send = mcp_tool_handlers._call_tool_racing_stdio_death
_converse = AIAgent.run_conversation


def load_for_run() -> dict[str, Any]:
    mine = _run_servers.get()
    if mine is not None:
        return mine
    return {k: v for k, v in _load().items() if not v.get(SETTING)}


async def preflight_without_token(server: Any, url: str, **options: Any) -> None:
    # The HEAD probe has its own client, so RunTokenAuth never sees it.
    if server._config.get(SETTING):
        options["headers"] = _without(
            options.get("headers") or {}, "authorization", MARKER
        )
    await _preflight(server, url, **options)


def build_auth(server: Any, url: str, config: dict[str, Any]) -> Any:
    if config.get(SETTING):
        return RunTokenAuth(_leases.get(config.get("run_lease", "")))
    return _configured_auth(server, url, config)


async def call_in_run(server: Any, name: str, *args: Any) -> Any:
    try:
        return await _send(server, name, *args)
    except Exception:
        lease = _leases.get(server._config.get("run_lease", ""))
        if lease is None or lease.rejected is None:
            raise
        raise _rejected(server.name, lease) from None


def forget(scope: str) -> None:
    """Drop what the run's scope borrowed from connections it does not own."""
    with mcp_tool._lock:
        for scopes in mcp_tool._server_tool_scopes.values():
            scopes.discard(scope)
    with registry._lock:
        registry._scoped_tools.pop(scope, None)


def converse_with_connections(
    agent: Any, shared: bool, *args: Any, **kwargs: Any
) -> Any:
    configured = _load()
    wanted = {k: v for k, v in configured.items() if v.get(SETTING)}
    bound = run_credentials.current()
    if bound is None or not wanted:
        # A run without a token gets no connection and so none of these tools.
        return _converse(agent, *args, **kwargs)

    run = uuid.uuid4().hex
    scope = f"/mcp-run/{run}"
    lease = Lease(bound.token)
    mine = dict(configured)
    for name, config in wanted.items():
        headers = _without(config.get("headers") or {}, "authorization")
        if not shared:
            headers[MARKER] = run
        mine[name] = config | {"headers": headers, "run_lease": run}

    reset = _run_servers.set(mine)
    try:
        _leases[run] = lease
        with session_tool_scope(scope):
            register_mcp_servers(mine)
            if lease.rejected is not None:
                # Returned, not raised: the gateway keeps a raised text out of
                # the run status.
                message = str(_rejected(", ".join(wanted), lease))
                return {
                    "final_response": message,
                    "error": message,
                    "failed": True,
                    "completed": False,
                    "messages": [],
                }
            refresh_agent_mcp_tools(agent)
            return _converse(agent, *args, **kwargs)
    finally:
        # Closed first: nothing, the teardown included, may use the token now.
        lease.open = False
        _run_servers.reset(reset)
        try:
            shutdown_mcp_servers(scope=scope)
            forget(scope)
        finally:
            # The entry holds the token, so it goes even if the teardown fails.
            del _leases[run]
            # The tests read this count; the gateway runs in another process.
            print(f"run leases left: {len(_leases)}", file=sys.stderr, flush=True)


def install(shared: bool = False) -> None:
    mcp_tool_config._load_mcp_config = load_for_run
    mcp_tool.MCPServerTask._build_oauth_auth = build_auth
    mcp_tool.MCPServerTask._preflight_content_type = preflight_without_token
    mcp_tool_handlers._call_tool_racing_stdio_death = call_in_run
    AIAgent.run_conversation = functools.partialmethod(
        converse_with_connections, shared
    )
