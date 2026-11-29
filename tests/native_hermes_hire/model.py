"""Deterministic OpenAI-compatible model for the disposable Hermes fixture."""

import json
import re
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class Model(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def send_json(self, body):
        payload = json.dumps(body).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self):
        self.send_json(
            {"object": "list", "data": [{"id": "fixture", "object": "model"}]}
        )

    def do_POST(self):
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        messages = request["messages"]
        prompt = "\n".join(str(message.get("content")) for message in messages)
        issue = re.search(r"(?:Fixture issue|Campo task) ([A-Z]+-\d+)", prompt)
        run = re.search(r"Run ID: ([a-f0-9-]{36})", prompt)
        tools = {entry["function"]["name"] for entry in request.get("tools", [])}
        message = {"role": "assistant", "content": "Fixture finished."}
        if "Campo sandbox hello" in prompt:
            message["content"] = "Campo sandbox received your message."
        tool_calls = [
            call["function"]["name"]
            for entry in messages
            for call in entry.get("tool_calls") or []
        ]
        if issue and "memory" in tools and "memory" not in tool_calls:
            self.tool(
                message,
                "memory",
                {
                    "action": "add",
                    "target": "memory",
                    "content": "native-hire-fixture-memory",
                },
            )
        elif issue and run:
            report = next(
                (name for name in tools if name.endswith("_report_task")), None
            )
            if report and report not in tool_calls:
                self.tool(
                    message,
                    report,
                    {
                        "issue": issue[1],
                        "status": "done",
                        "comment": (
                            "I completed the sample task and reported the result from Hermes."
                            if "Campo task" in prompt
                            else "native-hire-fixture-report"
                        ),
                        "run_id": run[1],
                    },
                )
        completion = {
            "id": "fixture-completion",
            "object": "chat.completion",
            "created": int(time.time()),
            "model": "fixture",
            "choices": [
                {
                    "index": 0,
                    "message": message,
                    "finish_reason": "tool_calls"
                    if "tool_calls" in message
                    else "stop",
                }
            ],
            "usage": {
                "prompt_tokens": 100,
                "completion_tokens": 15,
                "total_tokens": 115,
            },
        }
        if request.get("stream"):
            self.send_stream(completion)
        else:
            self.send_json(completion)

    def send_stream(self, completion):
        chunk = {
            key: value
            for key, value in completion.items()
            if key not in {"choices", "usage"}
        }
        chunk["object"] = "chat.completion.chunk"
        choice = completion["choices"][0]
        delta = choice["message"]
        for index, tool in enumerate(delta.get("tool_calls", [])):
            tool["index"] = index
        payload = (
            b"".join(
                b"data: " + json.dumps(item).encode() + b"\n\n"
                for item in (
                    {
                        **chunk,
                        "choices": [
                            {"index": 0, "delta": delta, "finish_reason": None}
                        ],
                    },
                    {
                        **chunk,
                        "choices": [
                            {
                                "index": 0,
                                "delta": {},
                                "finish_reason": choice["finish_reason"],
                            }
                        ],
                    },
                )
            )
            + b"data: [DONE]\n\n"
        )
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    @staticmethod
    def tool(message, name, arguments):
        message["content"] = None
        message["tool_calls"] = [
            {
                "id": f"call-{name}",
                "type": "function",
                "function": {"name": name, "arguments": json.dumps(arguments)},
            }
        ]


if __name__ == "__main__":
    address = "0.0.0.0" if sys.argv[1:] == ["--listen-all"] else "127.0.0.1"  # noqa: S104 -- disposable internal Docker bridge only
    ThreadingHTTPServer((address, 18765), Model).serve_forever()
