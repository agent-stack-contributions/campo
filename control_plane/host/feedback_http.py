"""Loopback HTTP and Streamable HTTP MCP endpoint for platform feedback."""

from __future__ import annotations

import hashlib
import hmac
import json
import socket
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlsplit

from control_plane.host.feedback_config import FeedbackRuntimeConfig
from control_plane.host.feedback_security import FeedbackError
from control_plane.host.feedback_service import FeedbackService

# The schema limits decoded characters, not JSON bytes. A 20,000-character body
# can expand to 240,000 bytes with non-BMP surrogate-pair escapes; 256 KiB leaves
# room for the title and MCP envelope. Larger requests are refused before reading;
# test escaped BMP and non-BMP bodies before changing this cap.
MAX_REQUEST_BYTES = 262_144
DEFAULT_PROTOCOL_VERSION = "2025-11-25"
SUPPORTED_PROTOCOL_VERSIONS = (
    "2025-11-25",
    "2025-06-18",
    "2025-03-26",
    "2024-11-05",
)
TOOL_NAME = "report_platform_issue"
TOOL_DESCRIPTION = (
    "File a generalized Campo platform-friction report after host-side redaction, "
    "deduplication, and rate limiting. Rewrite generic text if a draft is refused."
)
TOOL_SCHEMA = {
    "type": "object",
    "properties": {
        "title": {"type": "string", "maxLength": 200},
        "body": {"type": "string", "maxLength": 20000},
    },
    "required": ["title", "body"],
    "additionalProperties": False,
}


def _error_code(result: dict[str, Any]) -> bool:
    return result.get("status") in {
        "invalid",
        "forbidden",
        "rejected",
        "rate_limited",
        "delivery_unavailable",
        "delivery_failed",
        "outcome_unknown",
    }


class FeedbackHTTPServer(ThreadingHTTPServer):
    """Threaded loopback server with one injected host-side service."""

    daemon_threads = True

    def __init__(self, host: str, port: int, service: FeedbackService) -> None:
        self.address_family = socket.AF_INET6 if ":" in host else socket.AF_INET
        self.service = service
        super().__init__((host, port), FeedbackRequestHandler)


class FeedbackRequestHandler(BaseHTTPRequestHandler):
    """Serve only health, direct reporting, and the narrow MCP protocol."""

    server: FeedbackHTTPServer

    def log_message(self, _format: str, *args: Any) -> None:
        """Do not log request paths or payloads that could contain private text."""
        return

    def _send(
        self,
        status: int,
        payload: dict[str, Any],
        *,
        headers: dict[str, str] | None = None,
    ) -> None:
        raw = json.dumps(payload, sort_keys=True).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(raw)

    def _read_json(self) -> dict[str, Any]:
        try:
            length = int(self.headers.get("Content-Length", ""))
        except ValueError as error:
            raise FeedbackError("invalid Content-Length") from error
        if length < 0 or length > MAX_REQUEST_BYTES:
            raise FeedbackError("request body is too large")
        if self.headers.get_content_type() != "application/json":
            raise FeedbackError("Content-Type must be application/json")
        try:
            value: Any = json.loads(self.rfile.read(length))
        except (UnicodeError, ValueError) as error:
            raise FeedbackError("request body must be valid JSON") from error
        if not isinstance(value, dict):
            raise FeedbackError("request body must be a JSON object")
        return value

    def _profile(
        self,
        path: str,
        query: dict[str, list[str]],
        payload_profile: Any = None,
    ) -> str:
        parts = [part for part in path.split("/") if part]
        profile: str | None = None
        if len(parts) >= 2 and parts[0] in {"mcp", "report_platform_issue"}:
            if len(parts) != 2:
                raise FeedbackError("invalid feedback endpoint")
            profile = parts[1]
        if payload_profile is not None:
            if not isinstance(payload_profile, str):
                raise FeedbackError("profile must be a string")
            if profile is not None and profile != payload_profile:
                raise FeedbackError("profile does not match the endpoint")
            profile = payload_profile
        if profile is None:
            values = query.get("profile", [])
            if len(values) == 1:
                profile = values[0]
            else:
                allowed = self.server.service.config.allowed_profiles
                if len(allowed) == 1:
                    profile = next(iter(allowed))
                else:
                    raise FeedbackError(
                        "a profile is required for this feedback endpoint"
                    )
        return profile

    def _authorized(self, profile: str) -> bool:
        header = self.headers.get("Authorization", "")
        if not header.startswith("Bearer "):
            return False
        token = header[len("Bearer ") :]
        if not token or any(ch.isspace() for ch in token):
            return False
        expected = self.server.service.config.capability_hashes.get(profile)
        if expected is None:
            return False
        actual = hashlib.sha256(token.encode("utf-8")).hexdigest()
        return hmac.compare_digest(actual, expected)

    @staticmethod
    def _http_status(result: dict[str, Any]) -> int:
        status = result.get("status")
        if status in {"invalid"}:
            return 400
        if status == "forbidden":
            return 403
        if status in {"rejected", "dedupe_unavailable"}:
            return 422
        if status == "rate_limited":
            return 429
        if status in {"delivery_unavailable", "delivery_failed", "outcome_unknown"}:
            return 502
        return 200

    def _direct_report(self, path: str, query: dict[str, list[str]]) -> None:
        try:
            payload = self._read_json()
            if set(payload) - {"title", "body", "profile"}:
                raise FeedbackError("request contains unsupported fields")
            profile = self._profile(path, query, payload.get("profile"))
        except FeedbackError as error:
            self._send(400, {"status": "invalid", "error": str(error)})
            return
        if not self._authorized(profile):
            self._send(401, {"status": "forbidden", "error": "authentication_required"})
            return
        result = self.server.service.report(
            profile, payload.get("title"), payload.get("body")
        )
        self._send(self._http_status(result), result)

    @staticmethod
    def _rpc_result(request_id: Any, result: dict[str, Any]) -> dict[str, Any]:
        return {"jsonrpc": "2.0", "id": request_id, "result": result}

    @staticmethod
    def _rpc_error(request_id: Any, code: int, message: str) -> dict[str, Any]:
        return {
            "jsonrpc": "2.0",
            "id": request_id,
            "error": {"code": code, "message": message},
        }

    def _mcp_request(
        self, path: str, query: dict[str, list[str]]
    ) -> tuple[dict[str, Any], str] | None:
        try:
            payload = self._read_json()
            profile = self._profile(path, query)
        except FeedbackError as error:
            self._send(400, {"status": "invalid", "error": str(error)})
            return None
        if not self._authorized(profile):
            self._send(401, {"status": "forbidden", "error": "authentication_required"})
            return None
        return payload, profile

    def _mcp(self, path: str, query: dict[str, list[str]]) -> None:
        request = self._mcp_request(path, query)
        if request is None:
            return
        payload, profile = request
        request_id = payload.get("id")
        if payload.get("jsonrpc") != "2.0" or not isinstance(
            payload.get("method"), str
        ):
            self._send(400, self._rpc_error(request_id, -32600, "Invalid Request"))
            return
        method = payload["method"]
        result: dict[str, Any]
        if method == "notifications/initialized":
            self.send_response(202)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if method == "initialize":
            # Negotiate from the versions accepted by Hermes's Streamable HTTP
            # handshake (2025-03-26 added Streamable HTTP, 2025-06-18 added
            # structuredContent, and 2025-11-25 is the newest handshake version
            # supported by mcp 2.x; 2024-11-05 remains for older clients).
            # Returning a version outside the client's handshake set causes
            # ClientSession.initialize() to fail. Re-test against a real
            # Hermes MCP client and tests/test_host_feedback.py before changing.
            params = payload.get("params")
            offered = (
                params.get("protocolVersion") if isinstance(params, dict) else None
            )
            negotiated = (
                offered
                if offered in SUPPORTED_PROTOCOL_VERSIONS
                else DEFAULT_PROTOCOL_VERSION
            )
            result = {
                "protocolVersion": negotiated,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "campo-platform-feedback", "version": "1.0.0"},
            }
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = {
                "tools": [
                    {
                        "name": TOOL_NAME,
                        "description": TOOL_DESCRIPTION,
                        "inputSchema": TOOL_SCHEMA,
                    }
                ]
            }
        elif method == "tools/call":
            params = payload.get("params")
            if not isinstance(params, dict) or params.get("name") != TOOL_NAME:
                self._send(200, self._rpc_error(request_id, -32602, "Unknown tool"))
                return
            arguments = params.get("arguments")
            if not isinstance(arguments, dict) or set(arguments) - {"title", "body"}:
                self._send(
                    200, self._rpc_error(request_id, -32602, "Invalid arguments")
                )
                return
            report = self.server.service.report(
                profile, arguments.get("title"), arguments.get("body")
            )
            result = {
                "content": [
                    {
                        "type": "text",
                        "text": json.dumps(report, sort_keys=True),
                    }
                ],
                "isError": _error_code(report),
                "structuredContent": report,
            }
        else:
            self._send(200, self._rpc_error(request_id, -32601, "Method not found"))
            return
        self._send(200, self._rpc_result(request_id, result))

    def do_GET(self) -> None:
        path = urlsplit(self.path).path
        if path == "/health":
            self._send(200, {"status": "ok"})
        elif path == "/mcp" or path.startswith("/mcp/"):
            # This narrow endpoint does not offer an SSE stream; Streamable HTTP
            # requires 405 with Allow: POST so clients skip GET streaming cleanly.
            self._send(
                405,
                {"status": "method_not_allowed"},
                headers={"Allow": "POST"},
            )
        else:
            self._send(404, {"status": "not_found"})

    def do_POST(self) -> None:
        parsed = urlsplit(self.path)
        path = parsed.path
        query = parse_qs(parsed.query)
        if path == "/report_platform_issue" or path.startswith(
            "/report_platform_issue/"
        ):
            self._direct_report(path, query)
        elif path == "/mcp" or path.startswith("/mcp/"):
            self._mcp(path, query)
        else:
            self._send(404, {"status": "not_found"})


def serve(config: FeedbackRuntimeConfig) -> None:
    """Run the host-only endpoint until the systemd service is stopped."""
    service = FeedbackService(config)
    with FeedbackHTTPServer(config.listen_host, config.port, service) as server:
        server.serve_forever()
