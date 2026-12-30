"""Send per-run tokens through a real gateway to a synthetic MCP server.

Dummy values only. The model and the MCP server are fake; the gateway, its stores, the
admission and the Hermes MCP client are real. ``gateway`` mode drives ``POST /v1/runs`` through the whole scenario. ``shared`` runs only
two overlapping runs, with the prototype's per-run marker left out. ``faults`` needs no
gateway: it makes each step around a run raise and reads the token registry.

The server with run tokens answers as Paperclip's MCP gateway does: every POST needs a
valid token, there is no session ID, GET and HEAD are 405, and ``ping`` is not known.
A second server with a profile key stands for the other servers a profile may have.
"""

import contextlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import threading
import time
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any

HERE = str(Path(__file__).resolve().parent)
sys.path.append(HERE)  # -I leaves the script directory out

from hermes_mcp_run_token_servers import (  # type: ignore[import-not-found]  # noqa: E402
    EXPIRED,
    KEEPALIVE,
    PLAIN_KEY,
    PREFIX,
    PROFILE_KEY,
    Mcp,
    Plain,
    ToolModel,
    offered,
    plain_seen,
    prompts,
    release,
    seen,
    serve,
    tool_results,
)
from hermes_run_credentials_gateway_probe import (  # type: ignore[import-not-found]  # noqa: E402
    EVENT_LIMIT,
    LAUNCH,
    SERVER_KEY,
    Gateway,
    free_port,
    until,
)


def server_config(mcp: ThreadingHTTPServer) -> dict[str, Any]:
    return {
        "url": f"http://127.0.0.1:{mcp.server_port}/mcp",
        "run_token": True,
        # A profile key that must never stand in for a run token.
        "headers": {"Authorization": f"Bearer {PROFILE_KEY}"},
        "keepalive_interval": KEEPALIVE,
    }


def calls(tag: str) -> list[str | None]:
    return [r["auth"] for r in seen if r["method"] == "tools/call" and r["tag"] == tag]


def start(
    gateway: Gateway, tag: str, token: str | None, session: str | None = None
) -> str:
    body: dict[str, Any] = {"input": f"tag:{tag}:", "session_id": session or tag}
    if token is not None:
        body["run_credentials"] = {"run_id": f"pc-{tag}", "token": token}
    code, run = gateway.call("/v1/runs", body, tag)
    assert code == 202, run
    return str(run["run_id"])


def run(
    gateway: Gateway, tag: str, token: str | None, session: str | None = None
) -> dict[str, Any]:
    run_id = start(gateway, tag, token, session)
    status = gateway.finished(run_id)
    return {
        "status": status,
        "output": gateway.call(f"/v1/runs/{run_id}")[1].get("output"),
        "calls": calls(tag),
        "result": tool_results.get(tag),
        "tools": offered.get(tag),
    }


def ready(gateway: Gateway) -> None:
    until("the gateway", lambda: gateway.call("/v1/capabilities")[0] == 200)
    until("tool listing", lambda: any(r["method"] == "tools/list" for r in plain_seen))


def keepalives(token: str) -> int:
    """Requests an idle connection sends: one ping, then tools/list once it is refused."""
    auth = f"Bearer {PREFIX}{token}"
    methods = ("ping", "tools/list")
    return sum(r["method"] in methods and r["auth"] == auth for r in seen)


def overlap(gateway: Gateway) -> dict[str, Any]:
    """Two runs with a tool call open at the same time."""
    first = start(gateway, "hold-a", f"{PREFIX}a")
    until("call A", lambda: calls("hold-a"))
    second = start(gateway, "hold-b", f"{PREFIX}b")
    until("call B", lambda: calls("hold-b"))
    # Hermes sends no keepalive while a call is in flight, so end both calls and hold
    # the runs at their next model turn until each connection has pinged.
    release.setdefault("hold-a", threading.Event()).set()
    release.setdefault("hold-b", threading.Event()).set()
    before = keepalives("a"), keepalives("b")
    until(
        "keepalives",
        lambda: keepalives("a") > before[0] and keepalives("b") > before[1],
    )
    release.setdefault("after-hold-a", threading.Event()).set()
    first_status = gateway.finished(first)
    ended = len(seen)
    # A has ended while B is open. B's connection must go on working.
    later = keepalives("b")
    until("B's keepalive", lambda: keepalives("b") > later)
    release.setdefault("after-hold-b", threading.Event()).set()
    return {
        "status": [first_status, gateway.finished(second)],
        "a": calls("hold-a"),
        "b": calls("hold-b"),
        "a_after_end": sum(r["auth"] == f"Bearer {PREFIX}a" for r in seen[ended:]),
    }


def overlap_shared(gateway: Gateway) -> dict[str, Any]:
    """The control: B starts while A's call is open."""
    first = start(gateway, "hold-a", f"{PREFIX}a")
    until("call A", lambda: calls("hold-a"))
    second = start(gateway, "b", f"{PREFIX}b")
    until("B's model turn", lambda: any("tag:b:" in p for p in prompts))
    time.sleep(1)
    release.setdefault("hold-a", threading.Event()).set()
    release.setdefault("after-hold-a", threading.Event()).set()
    return {
        "status": [gateway.finished(first), gateway.finished(second)],
        "b": calls("b"),
    }


def launch(source: Path, port: int, out: Any, shared: bool) -> subprocess.Popen[bytes]:
    hook = (
        f"import hermes_mcp_run_token_prototype as hook\nhook.install({shared})\n"
        "runpy.run_module("
    )
    code = LAUNCH.replace("runpy.run_module(", hook).replace(
        "import agent, gateway, tools",
        f"sys.path.append({HERE!r})\nimport agent, gateway, tools",
    )
    environment = os.environ | {
        "HERMES_GATEWAY_NO_SUPERVISE": "1",
        "API_SERVER_ENABLED": "true",
        "API_SERVER_KEY": SERVER_KEY,
        "API_SERVER_PORT": str(port),
    }
    command = [
        sys.executable,
        "-I",
        "-B",
        "-c",
        code,
        str(source),
        "gateway",
        "run",
        "-vv",
    ]
    return subprocess.Popen(  # noqa: S603 -- this interpreter, fixed arguments
        command, cwd=source, env=environment, stdout=out, stderr=out
    )


def leases_left(log: Path) -> list[int]:
    """The registry size after each run's teardown, oldest first."""
    return [int(n) for n in re.findall(r"run leases left: (\d+)", log.read_text())]


def released(log: Path, count: int) -> list[int]:
    """Wait for ``count`` teardowns: a stopped run can report before its own."""
    until(f"{count} lease releases", lambda: len(leases_left(log)) >= count)
    return leases_left(log)


def scenario(gateway: Gateway, log: Path) -> dict[str, Any]:
    ready(gateway)
    result: dict[str, Any] = {"before_any_run": len(seen)}
    result["overlap"] = overlap(gateway)
    result["leases_after_overlap"] = released(log, 2)

    # Idle: no run, so no connection and nothing to send. Longer than a keepalive.
    idle = len(seen)
    time.sleep(KEEPALIVE + 2)
    result["while_idle"] = len(seen) - idle

    before = sum(r["method"] == "initialize" for r in seen)
    result["reconnect"] = run(gateway, "drop-c", f"{PREFIX}c")
    result["initializations"] = sum(r["method"] == "initialize" for r in seen) - before
    result["read_retry"] = run(gateway, "drop-read", f"{PREFIX}p")
    # Two runs of one session, which Hermes serves with one cached agent.
    result["session"] = [
        run(gateway, tag, token, "shared-session")
        for tag, token in (("s1", f"{PREFIX}s1"), ("s2", f"{PREFIX}s2"), ("s3", None))
    ]
    result["no_credentials"] = run(gateway, "none", None)
    result["plain"] = run(gateway, "plain", f"{PREFIX}n")

    cancelled = start(gateway, "hold-d", f"{PREFIX}d")
    until("call D", lambda: calls("hold-d"))
    code, _ = gateway.call(f"/v1/runs/{cancelled}/stop", {}, "stop-d")
    result["cancel"] = {"http": code, "status": gateway.finished(cancelled)}
    release.setdefault("hold-d", threading.Event()).set()
    result["after_cancel"] = run(gateway, "e", f"{PREFIX}e")

    result["revoked"] = run(gateway, "revoke", f"{PREFIX}v")
    before_expired = len(leases_left(log))
    result["expired"] = [run(gateway, f"x{i}", EXPIRED) for i in range(3)]
    result["leases_after_rejected"] = released(log, before_expired + 3)[-3:]
    result["after_expired"] = run(gateway, "f", f"{PREFIX}f")
    return result


def tool_messages(home: Path, session: str) -> list[str]:
    with contextlib.closing(sqlite3.connect(home / "state.db")) as store:
        rows = store.execute(
            "select content from messages where session_id = ? and role = 'tool'",
            (session,),
        ).fetchall()
    return [str(row[0]) for row in rows]


def restarted(gateway: Gateway, run_id: str) -> dict[str, Any]:
    reply = gateway.call(f"/v1/runs/{run_id}")[1]
    return {key: reply.get(key) for key in ("status", "error")}


def write_config(home: Path, model: Any, mcp: Any, plain: Any) -> None:
    config = {
        "model": {
            "default": "fake",
            "provider": "custom",
            "base_url": f"http://127.0.0.1:{model.server_port}/v1",
            "api_key": "dummy",
            "context_length": 200000,
        },
        "terminal": {"backend": "local", "cwd": str(home)},
        "approvals": {"mode": "off"},
        # How long a stopping gateway lets an open run finish before interrupting it.
        # API runs get the longer of the two, so both are set. The restart checks hold
        # a call open for the whole drain. Hermes's cron default (30 s) would use up
        # EVENT_LIMIT, which also bounds the gateway's exit. test_hermes_mcp_run_token
        # says what shorter values do and how to check under load.
        "agent": {"restart_drain_timeout": 1, "cron_drain_timeout": 1},
        "logging": {"level": "DEBUG"},
        "tools": {"tool_search": {"enabled": "off"}},
        "mcp_servers": {
            "probe": server_config(mcp),
            "plain": {
                "url": f"http://127.0.0.1:{plain.server_port}/mcp",
                "headers": {"Authorization": f"Bearer {PLAIN_KEY}"},
            },
        },
    }
    (home / "config.yaml").write_text(json.dumps(config))


def inspect(home: Path, log: Path) -> dict[str, Any]:
    result: dict[str, Any] = {}
    result["requests"] = seen
    result["plain_requests"] = plain_seen
    result["transcripts"] = {
        tag: tool_messages(home, tag) for tag in ("hold-d", "hold-r")
    }
    # Scan only after the gateway has exited so atomic state-file renames cannot race.
    saved = {
        str(p.relative_to(home)): p.read_bytes() for p in home.rglob("*") if p.is_file()
    }
    saved["gateway.log"] = log.read_bytes()
    result["files_scanned"] = sorted(saved)
    result["token_in_files"] = sorted(
        n for n, data in saved.items() if PREFIX.encode() in data
    )
    result["token_in_prompts"] = any(PREFIX in p for p in prompts)
    # Positive controls: the scan sees what is there, and the logs are verbose.
    result["profile_key_in_config"] = PROFILE_KEY.encode() in saved["config.yaml"]
    result["debug_logged"] = any(b" DEBUG " in data for data in saved.values())
    return result


def gateway_mode(source: Path, shared: bool) -> dict[str, Any]:
    home = Path(os.environ["HERMES_HOME"])
    home.mkdir(parents=True, exist_ok=True)
    model, mcp, plain = serve(ToolModel), serve(Mcp), serve(Plain)
    write_config(home, model, mcp, plain)
    log = home.parent / "gateway.log"
    with log.open("w") as out:
        port = free_port()
        process = launch(source, port, out, shared)
        try:
            gateway = Gateway(port, home)
            if shared:
                ready(gateway)
                return {"overlap": overlap_shared(gateway), "requests": seen}
            result = scenario(gateway, log)

            # Stop the gateway with a call open: once politely, once with a kill.
            def restart(stop: Any) -> tuple[subprocess.Popen[bytes], Gateway]:
                stop()
                process.wait(timeout=EVENT_LIMIT)
                seen_before = len(plain_seen)
                port = free_port()
                started = launch(source, port, out, shared)
                fresh = Gateway(port, home)
                until("the gateway", lambda: fresh.call("/v1/capabilities")[0] == 200)
                until(
                    "relisting",
                    lambda: any(
                        r["method"] == "tools/list" for r in plain_seen[seen_before:]
                    ),
                )
                return started, fresh

            process, gateway = restart(process.kill)
            for tag, how in (("hold-t", "terminate"), ("hold-r", "kill")):
                held = start(gateway, tag, f"{PREFIX}{tag}")
                until(f"call {tag}", lambda tag=tag: calls(tag))
                process, gateway = restart(getattr(process, how))
                release.setdefault(tag, threading.Event()).set()
                time.sleep(1)
                result[how] = restarted(gateway, held) | {"calls": calls(tag)}
            result["after_restart"] = run(gateway, "g", f"{PREFIX}g")
        except BaseException:
            sys.stderr.write(log.read_text()[-4000:])
            sys.stderr.write(json.dumps([seen[-20:], tool_results])[-4000:])
            raise
        finally:
            process.kill()
            process.wait()
            model.shutdown()
            mcp.shutdown()
            plain.shutdown()
    result |= inspect(home, log)
    return result


def faults_mode(tree: Path) -> dict[str, Any]:
    """Fail each step around a run, with the MCP client and the agent stubbed out."""
    sys.path.insert(0, str(tree))
    import hermes_mcp_run_token_prototype as hook  # type: ignore[import-not-found]

    def fail(*_args: Any, **_kwargs: Any) -> None:
        raise RuntimeError("injected")

    def ok(*_args: Any, **_kwargs: Any) -> None:
        pass

    hook.run_credentials.current = lambda: SimpleNamespace(token=f"{PREFIX}z")
    hook._load = lambda: {"probe": {"run_token": True}}
    hook.refresh_agent_mcp_tools = ok
    result = {}
    for broken in ("setup", "run", "shutdown", "forget"):
        held: list[int] = []
        hook.register_mcp_servers = (
            fail if broken == "setup" else lambda _, h=held: h.append(len(hook._leases))
        )
        hook._converse = fail if broken == "run" else ok
        hook.shutdown_mcp_servers = fail if broken == "shutdown" else ok
        hook.forget = fail if broken == "forget" else ok
        try:
            hook.converse_with_connections(None, False)
            raised = None
        except RuntimeError as error:
            raised = str(error)
        result[broken] = {"raised": raised, "held": held, "left": len(hook._leases)}
    return result


if __name__ == "__main__":
    mode, tree = sys.argv[1], Path(sys.argv[2])
    if mode == "faults":
        print(json.dumps(faults_mode(tree)))
    else:
        print(json.dumps(gateway_mode(tree, mode == "shared")))
