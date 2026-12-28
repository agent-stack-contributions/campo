"""Cancel a POST /v1/runs on a real gateway while its admission write waits, then retry.

Dummy values only. The model is fake; the gateway, its stores and the admission are real.
"""

import json
import os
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


class Model(BaseHTTPRequestHandler):
    """Answer every completion with plain text and record what was asked."""

    def log_message(self, *args: Any) -> None:
        pass

    def _send(self, content_type: str, raw: bytes) -> None:
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self) -> None:
        models = {"data": [{"id": "fake", "context_length": 200000}]}
        self._send("application/json", json.dumps(models).encode())

    def do_POST(self) -> None:
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        prompts.append(json.dumps(body.get("messages", [])))
        message = {"role": "assistant", "content": "done"}
        reply: dict[str, Any] = {"id": "x", "model": "fake"}
        if not body.get("stream"):
            reply["choices"] = [
                {"index": 0, "message": message, "finish_reason": "stop"}
            ]
            self._send("application/json", json.dumps(reply).encode())
            return
        chunks = [
            {"choices": [{"index": 0, "delta": message, "finish_reason": None}]},
            {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
        ]
        events = "".join(f"data: {json.dumps(reply | c)}\n\n" for c in chunks)
        self._send("text/event-stream", f"{events}data: [DONE]\n\n".encode())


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


def run_body(text: str, session: str) -> dict[str, Any]:
    credentials = {"run_id": "pc-run", "token": TOKEN}
    return {"input": text, "session_id": session, "run_credentials": credentials}


def scenario(gateway: Gateway) -> dict[str, Any]:
    until("the gateway", lambda: gateway.call("/v1/capabilities")[0] == 200)
    features = gateway.call("/v1/capabilities")[1]["features"]
    # Control: an undisturbed run with credentials reaches the model.
    code, control = gateway.call("/v1/runs", run_body("control", "one"), "control")
    assert code == 202, control
    control_status = gateway.finished(control["run_id"])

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
    saved = [p for p in gateway.home.rglob("*") if p.is_file()]
    return {
        "advertised": features.get("run_credentials"),
        "control": control_status,
        "control_asked_model": any("control" in p for p in prompts),
        "admitted_before_cancel": len(waiting),
        "admissions": [list(r) for r in rows(state, admitted)],
        "cancelled_asked_model": any("cancelled-input" in p for p in prompts),
        "retry_http": code,
        "retry_same_run": retry.get("run_id") == run_id,
        "retry_status": retry.get("status"),
        "token_saved_in": [p.name for p in saved if TOKEN.encode() in p.read_bytes()],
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
            return scenario(Gateway(port, home))
        except BaseException:
            sys.stderr.write(log.read_text()[-4000:])
            raise
        finally:
            process.kill()
            process.wait()
            model.shutdown()


if __name__ == "__main__":
    print(json.dumps(main(Path(sys.argv[1]))))
