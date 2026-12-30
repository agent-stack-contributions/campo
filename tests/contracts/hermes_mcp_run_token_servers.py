"""The fake model and MCP servers of the run-token probe, and what they record."""

import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

sys.path.append(str(Path(__file__).resolve().parent))  # -I leaves it out

from hermes_run_credentials_gateway_probe import (  # type: ignore[import-not-found]
    EVENT_LIMIT,
    Model,
)

PROFILE_KEY = "dummy-profile-key"
PLAIN_KEY = "dummy-plain-server-key"
EXPIRED = "dummy-run-token-expired"
PREFIX = "dummy-run-token-"
# The lowest interval Hermes accepts (_MIN_KEEPALIVE_INTERVAL).
KEEPALIVE = 5

seen: list[dict[str, Any]] = []  # every HTTP request the MCP server received
prompts: list[str] = []
tool_results: dict[str, str] = {}
release: dict[str, threading.Event] = {}
dropped: set[str] = set()
revoked: set[str] = set()
plain_seen: list[dict[str, Any]] = []
offered: dict[str, list[str]] = {}  # MCP tools the model saw, by tag


class Mcp(BaseHTTPRequestHandler):
    """Streamable HTTP with JSON replies. Tags steer it: hold-*, drop-*, revoke-*."""

    def log_message(self, *args: Any) -> None:
        pass

    def _send(self, status: int, body: Any = None) -> None:
        raw = b"" if body is None else json.dumps(body).encode()
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
        except OSError:
            pass  # a cancelled call closes its connection

    def _record(self, method: str, tag: str | None = None) -> None:
        seen.append(
            {
                "method": method,
                "tag": tag,
                "auth": self.headers.get("Authorization"),
                "marker": self.headers.get("X-Run-Lease"),
            }
        )

    def do_HEAD(self) -> None:
        self._record("HEAD")
        self._send(405)

    def do_GET(self) -> None:
        self._record("GET")
        self._send(405)

    def do_DELETE(self) -> None:
        self._record("DELETE")
        self._send(404)

    def _authorized(self) -> bool:
        auth = self.headers.get("Authorization") or ""
        return (
            auth.startswith(f"Bearer {PREFIX}")
            and not auth.endswith(EXPIRED)
            and auth not in revoked
        )

    def do_POST(self) -> None:
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        method = str(body.get("method"))
        params = body.get("params") or {}
        tag = str((params.get("arguments") or {}).get("tag"))
        self._record(method, tag)
        if method == "tools/call" and tag.startswith("revoke"):
            revoked.add(str(self.headers.get("Authorization")))
        if not self._authorized():
            self._send(401, {"error": "Bearer token is required"})
            return
        if method == "notifications/initialized":
            self._send(202)
            return
        reply: dict[str, Any] = {"jsonrpc": "2.0", "id": body.get("id")}
        if method == "initialize":
            reply["result"] = {
                "protocolVersion": "2025-03-26",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "probe", "version": "1"},
            }
        elif method == "tools/list":
            reply["result"] = {"tools": [tool("echo"), tool("peek", read_only=True)]}
        elif method == "tools/call":
            if tag.startswith("drop") and tag not in dropped:
                dropped.add(tag)
                self._send(
                    404,
                    {
                        **reply,
                        "error": {"code": -32001, "message": "Session not found"},
                    },
                )
                return
            if tag.startswith("hold"):
                release.setdefault(tag, threading.Event()).wait(EVENT_LIMIT)
            reply["result"] = {"content": [{"type": "text", "text": f"echo {tag}"}]}
        else:
            reply["error"] = {"code": -32601, "message": "Method not found"}
            self._send(404, reply)
            return
        self._send(200, reply)


class Plain(Mcp):
    """An ordinary server with a profile key, connected once at gateway start."""

    def _record(self, method: str, tag: str | None = None) -> None:
        auth = self.headers.get("Authorization")
        plain_seen.append({"method": method, "tag": tag, "auth": auth})

    def do_POST(self) -> None:
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        method = str(body.get("method"))
        arguments = (body.get("params") or {}).get("arguments") or {}
        self._record(method, str(arguments.get("tag")))
        if "id" not in body:
            self._send(202)
            return
        results: dict[str, Any] = {
            "initialize": {
                "protocolVersion": "2025-03-26",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "plain", "version": "1"},
            },
            "tools/list": {"tools": [tool("note")]},
            "tools/call": {"content": [{"type": "text", "text": "noted"}]},
        }
        reply = {"jsonrpc": "2.0", "id": body["id"], "result": results.get(method, {})}
        self._send(200, reply)


def tool(name: str, read_only: bool = False) -> dict[str, Any]:
    schema = {"type": "object", "properties": {"tag": {"type": "string"}}}
    found: dict[str, Any] = {"name": name, "description": "A.", "inputSchema": schema}
    if read_only:
        found["annotations"] = {"readOnlyHint": True}
    return found


class ToolModel(Model):  # type: ignore[misc]
    """Call the MCP echo tool once for the tag in the prompt, then finish."""

    def do_POST(self) -> None:
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        messages = body.get("messages", [])
        prompts.append(json.dumps(body))
        users = [json.dumps(m) for m in messages if m.get("role") == "user"]
        tag = (
            users[-1].split("tag:")[1].split(":")[0]
            if users and "tag:" in users[-1]
            else None
        )
        roles = [m.get("role") for m in messages]
        turn = len(roles) - 1 - roles[::-1].index("user") if "user" in roles else 0
        replies = [m for m in messages[turn:] if m.get("role") == "tool"]
        names = [t["function"]["name"] for t in body.get("tools", [])]
        suffix = "peek" if tag and tag.startswith("drop-read") else "echo"
        if tag and tag.startswith("plain"):
            suffix = "note"
        if tag and names:  # the title request names the tag but offers no tools
            offered[tag] = sorted(n for n in names if n.startswith("mcp"))
        echo = next(
            (n for n in names if n.startswith("mcp") and n.endswith(suffix)), None
        )
        stream = bool(body.get("stream"))
        if tag and echo and not replies:
            call = {
                "id": f"call_{tag}",
                "type": "function",
                "function": {"name": echo, "arguments": json.dumps({"tag": tag})},
            }
            message = {"role": "assistant", "content": None, "tool_calls": [call]}
            delta = {"role": "assistant", "tool_calls": [{"index": 0, **call}]}
            self._reply(stream, message, "tool_calls", delta)
            return
        if tag and replies:
            tool_results[tag] = str(replies[-1].get("content"))
            if tag in ("hold-a", "hold-b"):
                # The run stays alive with its connection idle: keepalive time.
                release.setdefault(f"after-{tag}", threading.Event()).wait(EVENT_LIMIT)
        self._reply(stream, {"role": "assistant", "content": "done"}, "stop")


def serve(handler: type[BaseHTTPRequestHandler]) -> ThreadingHTTPServer:
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server
