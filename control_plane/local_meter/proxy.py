"""Transparent OpenAI-compatible proxy that attaches local GPU energy and wear costs."""

from __future__ import annotations

import http.client
import json
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlsplit

from control_plane.local_meter.nvml import EnergyReading, NvmlReader
from control_plane.local_meter.pricing import MeterConfig, calculate_attributed_cost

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


@dataclass
class _ActiveSpan:
    """Mutable energy and time accumulator for one in-flight metered request."""

    start_time: float
    attributed_seconds: float = 0.0
    attributed_energy_mj: float = 0.0
    energy_valid: bool = True


@dataclass(frozen=True)
class MeteredSpan:
    """Settled energy and wall-time slice attributed to one finished request."""

    wall_seconds: float
    attributed_seconds: float
    attributed_energy_mj: float | None


class _EnergyLedger:
    """Split each GPU energy and wall-time sub-interval across active requests.

    Whenever any metered request starts or ends, the ledger reads the monotonic
    clock and cumulative NVML energy counter and divides the elapsed sub-interval
    equally among all requests active during that slice. Summed attributed energy
    and time across overlapping requests therefore equal the exact measured delta.
    """

    def __init__(
        self,
        read_energy: Callable[[], EnergyReading | None],
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._lock = threading.Lock()
        self._read_energy = read_energy
        self._clock = clock
        self._active: list[_ActiveSpan] = []
        self._last_time: float = 0.0
        self._last_energy_mj: int | None = None

    def _advance_locked(self) -> tuple[float, int | None]:
        now_time = self._clock()
        reading = self._read_energy()
        now_mj = reading.total_millijoules if reading is not None else None
        count = len(self._active)
        if count > 0:
            delta_seconds = max(now_time - self._last_time, 0.0)
            share_seconds = delta_seconds / count
            valid_delta = (
                self._last_energy_mj is not None
                and now_mj is not None
                and now_mj >= self._last_energy_mj
            )
            share_mj = (
                (now_mj - self._last_energy_mj) / count
                if valid_delta
                and now_mj is not None
                and self._last_energy_mj is not None
                else None
            )
            for span in self._active:
                span.attributed_seconds += share_seconds
                if share_mj is None:
                    span.energy_valid = False
                else:
                    span.attributed_energy_mj += share_mj
        self._last_time = now_time
        self._last_energy_mj = now_mj
        return now_time, now_mj

    def enter(self) -> _ActiveSpan:
        with self._lock:
            now_time, now_mj = self._advance_locked()
            span = _ActiveSpan(start_time=now_time, energy_valid=now_mj is not None)
            self._active.append(span)
            return span

    def leave(self, span: _ActiveSpan) -> MeteredSpan:
        with self._lock:
            now_time, _ = self._advance_locked()
            if span in self._active:
                self._active.remove(span)
            return MeteredSpan(
                wall_seconds=max(now_time - span.start_time, 0.0),
                attributed_seconds=span.attributed_seconds,
                attributed_energy_mj=(
                    span.attributed_energy_mj if span.energy_valid else None
                ),
            )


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
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.config = config
        if energy_reader is not None:
            self._nvml: NvmlReader | None = None
            read_energy: Callable[[], EnergyReading | None] = energy_reader
        else:
            nvml = NvmlReader(config.power.gpu_indices)
            self._nvml = nvml
            read_energy = nvml.read_energy_mj
        self.ledger = _EnergyLedger(read_energy, clock=clock)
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

        span = self.server.ledger.enter() if metered else None
        settled_span: MeteredSpan | None = None

        def finish_span() -> MeteredSpan | None:
            nonlocal settled_span
            if span is None:
                return None
            if settled_span is None:
                settled_span = self.server.ledger.leave(span)
            return settled_span

        conn = self._open_upstream()
        try:
            upstream_path = (self.server.upstream.path.rstrip("/") or "") + self.path
            conn.request(self.command, upstream_path, body=body, headers=headers)
            resp = conn.getresponse()
            content_type = resp.getheader("Content-Type", "")
            is_sse = metered and "text/event-stream" in content_type.lower()

            def settle_cost() -> dict[str, Any] | None:
                result = finish_span()
                if not metered or resp.status != 200 or result is None:
                    return None
                cost = calculate_attributed_cost(
                    self.server.config,
                    attributed_seconds=result.attributed_seconds,
                    attributed_energy_mj=result.attributed_energy_mj,
                    wall_seconds=result.wall_seconds,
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
            finish_span()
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
