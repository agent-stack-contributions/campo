"""Exercise POST /v1/runs on a real gateway: live terminal tool env, cancel, and retry.

Dummy values only. The model is fake; the gateway, its stores and the admission are real.
"""

import json
import os
import re
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

SERVER_KEY = "dummy-server-key-0123456789"
TOKEN = "dummy-cancel-token"  # noqa: S105 -- a dummy value
LIVE_TOKEN = "dummy-live-tool-token"  # noqa: S105 -- a dummy value
TOOL_COMMAND = "python3 -c \"import hashlib, json, os; k = os.environ.get('PAPERCLIP_API_KEY'); print(json.dumps({'run': os.environ.get('PAPERCLIP_RUN_ID'), 'task': os.environ.get('PAPERCLIP_TASK_ID'), 'key_sha256': None if k is None else hashlib.sha256(k.encode()).hexdigest()}))\""
# hermes_cli follows its own symlink back to the unpatched tree, so bind the
# patched packages before it can. aiohttp keeps a handler running after its client
# leaves unless told otherwise; turning that on lets a disconnect cancel it, and
# is the only change to the gateway's behaviour.
LAUNCH = """
import runpy, sys
sys.path.insert(0, sys.argv.pop(1))
import agent, gateway, tools
from aiohttp import web
init = web.AppRunner.__init__
web.AppRunner.__init__ = lambda self, app, **kw: init(
    self, app, **{**kw, "handler_cancellation": True})
runpy.run_module("hermes_cli.main", run_name="__main__", alter_sys=True)
"""
# Time limits, in seconds. They only turn a hang into a failure: every wait returns
# as soon as its event happens, and the whole test took 12 s when they were set.
# One HTTP call. Shorter than EVENT_LIMIT, so a hung call cannot use up a poll. A
# worker too slow to answer the control or retry request in time fails the test.
REQUEST_LIMIT = 10
# One polled event, such as the gateway starting or a run finishing. A slow worker
# fails with the event's name. The "cancel" wait and the settle delay happen while
# state.db is locked, and the gateway gives up on its write after 20 s, so raising
# this cannot buy that span more time. The test file's outer guard covers the sum.
EVENT_LIMIT = 30
# Margin for the handler to get from reserving the key into the blocked write.
SETTLE = 0.5
# Before changing any of these, run this test with --durations=1 on the CI worker.
prompts: list[str] = []
tool_outputs: dict[str, str] = {}


def _prompt_tag(messages: list[dict[str, Any]]) -> str | None:
    text = json.dumps(messages)
    for tag in ("tool-check-without", "tool-check-with"):
        if tag in text:
            return tag
    return None


class Model(BaseHTTPRequestHandler):
    """Answer completions with plain text or one terminal tool call, recording prompts."""

    def log_message(self, *args: Any) -> None:
        pass

    def _send(self, content_type: str, raw: bytes) -> None:
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _reply(
        self,
        stream: bool,
        message: dict[str, Any],
        finish_reason: str,
        delta: dict[str, Any] | None = None,
    ) -> None:
        reply: dict[str, Any] = {"id": "x", "model": "fake"}
        if not stream:
            reply["choices"] = [
                {"index": 0, "message": message, "finish_reason": finish_reason}
            ]
            self._send("application/json", json.dumps(reply).encode())
            return
        chunks = [
            {
                "choices": [
                    {
                        "index": 0,
                        "delta": message if delta is None else delta,
                        "finish_reason": None,
                    }
                ]
            },
            {"choices": [{"index": 0, "delta": {}, "finish_reason": finish_reason}]},
        ]
        events = "".join(f"data: {json.dumps(reply | c)}\n\n" for c in chunks)
        self._send("text/event-stream", f"{events}data: [DONE]\n\n".encode())

    def do_GET(self) -> None:
        models = {"data": [{"id": "fake", "context_length": 200000}]}
        self._send("application/json", json.dumps(models).encode())

    def do_POST(self) -> None:
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        messages = body.get("messages", [])
        prompts.append(json.dumps(messages))
        tag = _prompt_tag(messages)
        tool_replies = [m for m in messages if m.get("role") == "tool"]
        if tag is not None and not tool_replies:
            args = json.dumps({"command": TOOL_COMMAND})
            call = {
                "id": f"call_{tag}",
                "type": "function",
                "function": {"name": "terminal", "arguments": args},
            }
            message = {"role": "assistant", "content": None, "tool_calls": [call]}
            delta = {
                "role": "assistant",
                "tool_calls": [{"index": 0, **call}],
            }
            self._reply(bool(body.get("stream")), message, "tool_calls", delta)
            return
        if tag is not None and tool_replies:
            content = tool_replies[-1].get("content", "")
            tool_outputs[tag] = (
                content if isinstance(content, str) else json.dumps(content)
            )
        self._reply(
            bool(body.get("stream")), {"role": "assistant", "content": "done"}, "stop"
        )


def parse_tool_env(raw: str) -> dict[str, Any]:
    try:
        outer = json.loads(raw)
        if isinstance(outer, dict) and isinstance(outer.get("output"), str):
            raw = outer["output"]
    except ValueError:
        pass
    match = re.search(r"\{[^{}]*key_sha256[^{}]*\}", raw)
    assert match is not None, raw
    return dict(json.loads(match.group(0)))


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def until(what: str, check: Callable[[], Any]) -> Any:
    """Poll for an event, and name it if it never happens."""
    deadline = time.monotonic() + EVENT_LIMIT
    while time.monotonic() < deadline:
        try:
            found = check()
        except (OSError, sqlite3.Error):
            found = None
        if found:
            return found
        time.sleep(0.05)
    raise TimeoutError(what)


def rows(database: Path, query: str) -> list[tuple[Any, ...]]:
    with closing(sqlite3.connect(f"file:{database}?mode=ro", uri=True)) as store:
        return store.execute(query).fetchall()


class Gateway:
    def __init__(self, port: int, home: Path) -> None:
        self.port, self.home = port, home

    def call(
        self, path: str, body: dict[str, Any] | None = None, key: str = ""
    ) -> tuple[int, dict[str, Any]]:
        headers = {"Authorization": f"Bearer {SERVER_KEY}"}
        if body is not None:
            headers |= {"Content-Type": "application/json", "Idempotency-Key": key}
        request = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{path}",
            data=None if body is None else json.dumps(body).encode(),
            headers=headers,
        )
        try:
            with urllib.request.urlopen(request, timeout=REQUEST_LIMIT) as reply:  # noqa: S310
                return reply.status, json.load(reply)
        except urllib.error.HTTPError as error:
            return error.code, json.loads(error.read())

    def send_and_stay(self, body: dict[str, Any], key: str) -> socket.socket:
        """Send a run request and leave the connection open, unanswered."""
        raw = json.dumps(body).encode()
        head = (
            "POST /v1/runs HTTP/1.1\r\nHost: 127.0.0.1\r\n"
            f"Authorization: Bearer {SERVER_KEY}\r\n"
            f"Idempotency-Key: {key}\r\nContent-Type: application/json\r\n"
            f"Content-Length: {len(raw)}\r\n\r\n"
        )
        client = socket.create_connection(("127.0.0.1", self.port))
        client.sendall(head.encode() + raw)
        return client

    def finished(self, run_id: str) -> str:
        def status() -> str | None:
            found = self.call(f"/v1/runs/{run_id}")[1].get("status")
            return found if found in {"completed", "failed", "cancelled"} else None

        return str(until(f"run {run_id} to finish", status))


def run_body(
    text: str,
    session: str,
    token: str = TOKEN,
    *,
    run_id: str = "pc-run",
    task_id: str | None = None,
) -> dict[str, Any]:
    credentials: dict[str, str] = {"run_id": run_id, "token": token}
    if task_id is not None:
        credentials["task_id"] = task_id
    return {"input": text, "session_id": session, "run_credentials": credentials}


def scenario(gateway: Gateway) -> dict[str, Any]:
    until("the gateway", lambda: gateway.call("/v1/capabilities")[0] == 200)
    features = gateway.call("/v1/capabilities")[1]["features"]
    # Control: an undisturbed run with credentials reaches the model.
    code, control = gateway.call("/v1/runs", run_body("control", "one"), "control")
    assert code == 202, control
    control_status = gateway.finished(control["run_id"])

    # Live terminal tool turn with run_credentials, then one without.
    with_body = run_body(
        "tool-check-with",
        "three",
        LIVE_TOKEN,
        run_id="pc-live",
        task_id="task-live",
    )
    code, with_run = gateway.call("/v1/runs", with_body, "tool-with")
    assert code == 202, with_run
    with_status = gateway.finished(with_run["run_id"])

    without_body = {"input": "tool-check-without", "session_id": "four"}
    code, without_run = gateway.call("/v1/runs", without_body, "tool-without")
    assert code == 202, without_run
    without_status = gateway.finished(without_run["run_id"])

    state = gateway.home / "state.db"
    reserved = (
        "SELECT run_id, json_extract(status_json, '$.status') FROM run_idempotency"
        " WHERE idempotency_key = 'cancelled'"
    )
    admitted = (
        "SELECT status, outcome FROM session_admissions"
        " WHERE payload_json LIKE '%cancelled-input%'"
    )
    body = run_body("cancelled-input", "two")
    idempotency = gateway.home / "runs_idempotency.db"
    with closing(sqlite3.connect(state, isolation_level=None)) as lock:
        lock.execute("BEGIN IMMEDIATE")  # the real admission write now waits
        client = gateway.send_and_stay(body, "cancelled")
        run_id = until("the key", lambda: rows(idempotency, reserved))[0][0]
        time.sleep(SETTLE)
        waiting = rows(state, admitted)
        client.close()
        # Recorded by the cancelled handler, while the write is still blocked.
        until("cancel", lambda: rows(idempotency, reserved)[0][1] == "failed")
        lock.execute("ROLLBACK")
    until(
        "the admission to settle",
        lambda: [r for r in rows(state, admitted) if r[0] == "terminal"],
    )
    code, retry = gateway.call("/v1/runs", body, "cancelled")
    return {
        "advertised": features.get("run_credentials"),
        "control": control_status,
        "control_asked_model": any("control" in p for p in prompts),
        "tool_with_status": with_status,
        "tool_with_env": parse_tool_env(tool_outputs["tool-check-with"]),
        "tool_without_status": without_status,
        "tool_without_env": parse_tool_env(tool_outputs["tool-check-without"]),
        "admitted_before_cancel": len(waiting),
        "admissions": [list(r) for r in rows(state, admitted)],
        "cancelled_asked_model": any("cancelled-input" in p for p in prompts),
        "retry_http": code,
        "retry_same_run": retry.get("run_id") == run_id,
        "retry_status": retry.get("status"),
    }


def main(source: Path) -> dict[str, Any]:
    home = Path(os.environ["HERMES_HOME"])
    home.mkdir(parents=True, exist_ok=True)
    model = ThreadingHTTPServer(("127.0.0.1", 0), Model)
    threading.Thread(target=model.serve_forever, daemon=True).start()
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
    }
    (home / "config.yaml").write_text(json.dumps(config))
    port = free_port()
    environment = os.environ | {
        "HERMES_GATEWAY_NO_SUPERVISE": "1",
        "API_SERVER_ENABLED": "true",
        "API_SERVER_KEY": SERVER_KEY,
        "API_SERVER_PORT": str(port),
    }
    log = home.parent / "gateway.log"
    command = [sys.executable, "-I", "-B", "-c", LAUNCH, str(source), "gateway", "run"]
    with log.open("w") as out:
        process = subprocess.Popen(  # noqa: S603 -- this interpreter, fixed arguments
            command, cwd=source, env=environment, stdout=out, stderr=out
        )
        try:
            result = scenario(Gateway(port, home))
        except BaseException:
            sys.stderr.write(log.read_text()[-4000:])
            raise
        finally:
            process.kill()
            process.wait()
            model.shutdown()
    # Scan only after the gateway has exited so atomic state-file renames cannot race.
    tokens = (TOKEN.encode(), LIVE_TOKEN.encode())
    saved = [p for p in home.rglob("*") if p.is_file()]
    result["token_saved_in"] = [
        p.name for p in saved if any(token in p.read_bytes() for token in tokens)
    ]
    return result


if __name__ == "__main__":
    print(json.dumps(main(Path(sys.argv[1]))))
