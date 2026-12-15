"""Transparent OpenAI-compatible proxy that attaches local GPU energy and wear costs."""

from __future__ import annotations

import http.client
import json
import threading
import time
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlsplit

from control_plane.local_meter.nvml import EnergyReading, NvmlReader
from control_plane.local_meter.pricing import MeterConfig, calculate_request_cost

METERED_PATHS = ("/v1/chat/completions", "/v1/completions", "/v1/responses")
HOP_BY_HOP = frozenset(
    {
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "te",
        "trailers",
        "transfer-encoding",
        "upgrade",
    }
)


class _ConcurrencyTracker:
    """Track overlapping metered requests so shared GPU energy is not double-counted."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._active = 0

    def enter(self) -> int:
        with self._lock:
            self._active += 1
            return self._active

    def leave(self) -> int:
        with self._lock:
            observed = max(self._active, 1)
            self._active = max(self._active - 1, 0)
            return observed


def inject_cost_into_json(body: bytes, cost_fields: dict[str, Any] | None) -> bytes:
    """Attach usage.cost and usage.cost_details to a non-streaming JSON response."""
    if not cost_fields:
        return body
    try:
        payload = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return body
    if not isinstance(payload, dict) or not isinstance(payload.get("usage"), dict):
        return body
    payload["usage"] = {**payload["usage"], **cost_fields}
    return json.dumps(payload, separators=(",", ":")).encode("utf-8")


def inject_cost_into_sse_line(
    line: bytes, cost_fields: Callable[[], dict[str, Any] | None]
) -> bytes:
    """Attach usage.cost to any SSE data frame carrying a non-null usage object."""
    if not line.startswith(b"data:"):
        return line
    raw = line[5:].strip()
    if not raw or raw == b"[DONE]":
        return line
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return line
    if not isinstance(payload, dict) or not isinstance(payload.get("usage"), dict):
        return line
    fields = cost_fields()
    if not fields:
        return line
    payload["usage"] = {**payload["usage"], **fields}
    ending = b"\r\n" if line.endswith(b"\r\n") else b"\n"
    return (
        b"data: " + json.dumps(payload, separators=(",", ":")).encode("utf-8") + ending
    )


class LocalMeterServer(ThreadingHTTPServer):
    """HTTP server that forwards requests to a local model server and meters GPU cost."""

    allow_reuse_address = True

    def __init__(
        self,
        config: MeterConfig,
        energy_reader: Callable[[], EnergyReading | None] | None = None,
    ) -> None:
        self.config = config
        if energy_reader is not None:
            self._nvml: NvmlReader | None = None
            self.read_energy: Callable[[], EnergyReading | None] = energy_reader
        else:
            nvml = NvmlReader(config.power.gpu_indices)
            self._nvml = nvml
            self.read_energy = nvml.read_energy_mj
        self.concurrency = _ConcurrencyTracker()
        self.upstream = urlsplit(config.upstream_url)
        super().__init__(config.listen, _MeterHandler)


class _MeterHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server: LocalMeterServer

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return

    def do_GET(self) -> None:
        self._forward(metered=False)

    def do_POST(self) -> None:
        path = urlsplit(self.path).path.rstrip("/")
        self._forward(metered=path in METERED_PATHS)

    def _open_upstream(self) -> http.client.HTTPConnection:
        host = self.server.upstream.hostname or "127.0.0.1"
        if self.server.upstream.scheme == "https":
            return http.client.HTTPSConnection(
                host, self.server.upstream.port or 443, timeout=600
            )
        return http.client.HTTPConnection(
            host, self.server.upstream.port or 80, timeout=600
        )

    def _forward(self, *, metered: bool) -> None:
        length = int(self.headers.get("Content-Length", "0") or "0")
        body = self.rfile.read(length) if length > 0 else b""
        headers = {
            k: v
            for k, v in self.headers.items()
            if k.lower() not in HOP_BY_HOP and k.lower() != "host"
        }
        headers["Accept-Encoding"] = "identity"

        start_time = time.monotonic()
        start_energy = self.server.read_energy() if metered else None
        entered = self.server.concurrency.enter() if metered else 1
        released = not metered

        def release_slot() -> int:
            nonlocal released
            if released:
                return max(entered, 1)
            released = True
            return max(entered, self.server.concurrency.leave())

        conn = self._open_upstream()
        try:
            upstream_path = (self.server.upstream.path.rstrip("/") or "") + self.path
            conn.request(self.command, upstream_path, body=body, headers=headers)
            resp = conn.getresponse()
            content_type = resp.getheader("Content-Type", "")
            is_sse = metered and "text/event-stream" in content_type.lower()

            def settle_cost() -> dict[str, Any] | None:
                observed = release_slot()
                if not metered or resp.status != 200:
                    return None
                end_energy = self.server.read_energy()
                cost = calculate_request_cost(
                    self.server.config,
                    duration_seconds=time.monotonic() - start_time,
                    start_energy_mj=(
                        start_energy.total_millijoules if start_energy else None
                    ),
                    end_energy_mj=end_energy.total_millijoules if end_energy else None,
                    concurrency_share=1.0 / observed,
                )
                return cost.to_usage_fields() if cost else None

            if is_sse:
                self._relay_sse(resp, settle_cost)
            else:
                raw = resp.read()
                cost_fields = settle_cost() if metered else None
                out = inject_cost_into_json(raw, cost_fields) if metered else raw
                self._write_response(resp, out)
        except Exception as exc:
            msg = json.dumps({"error": {"message": f"upstream error: {exc}"}}).encode()
            self.send_response(502)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(msg)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(msg)
        finally:
            release_slot()
            conn.close()

    def _write_response(self, resp: http.client.HTTPResponse, body: bytes) -> None:
        self.send_response(resp.status, resp.reason)
        for key, value in resp.getheaders():
            if key.lower() in HOP_BY_HOP or key.lower() == "content-length":
                continue
            self.send_header(key, value)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def _relay_sse(
        self,
        resp: http.client.HTTPResponse,
        settle_cost: Callable[[], dict[str, Any] | None],
    ) -> None:
        settled = False

        def once() -> dict[str, Any] | None:
            nonlocal settled
            if settled:
                return None
            settled = True
            return settle_cost()

        self.send_response(resp.status, resp.reason)
        for key, value in resp.getheaders():
            if key.lower() in HOP_BY_HOP or key.lower() == "content-length":
                continue
            self.send_header(key, value)
        self.send_header("Connection", "close")
        self.end_headers()
        while True:
            line = resp.readline()
            if not line:
                break
            self.wfile.write(inject_cost_into_sse_line(line, once))
            self.wfile.flush()
