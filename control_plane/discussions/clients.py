"""HTTP clients for Zulip bot posts, Hermes `/v1/runs`, and Paperclip issues.

Uses only the Python standard library and Campo's leaf `paperclip_owner` helper
so the roundtable engine adds zero new runtime dependencies.
"""

from __future__ import annotations

import base64
import json
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any

from control_plane.clients.paperclip import paperclip_owner

# Matches terminal run states emitted by Hermes `gateway/platforms/api_server_runs.py`
# (`_finish` / `TERMINAL_STATUSES` on the pinned `CAMPO_HERMES_MANAGED_IMAGE`).
# If an upgraded Hermes image renames or adds a terminal status, polling waits until
# `timeout_seconds` and calls `/stop`; re-check `api_server_runs.py` before bumping Hermes.
TERMINAL_RUN_STATUSES = frozenset({"completed", "failed", "cancelled", "interrupted"})
DEFAULT_HTTP_TIMEOUT_SECONDS = 30.0
DEFAULT_POLL_INTERVAL_SECONDS = 2.0


def extract_host_header(public_url: str, api_base_url: str) -> str | None:
    """Return the public `Host` header when calling Zulip via a loopback origin.

    When Zulip sits behind an external SSO proxy such as Cloudflare Access, host
    services call the local Zulip container directly (`http://127.0.0.1:8080`)
    while sending the public hostname in `Host` so Zulip accepts the request.
    """
    pub = urllib.parse.urlsplit(public_url.strip())
    api = urllib.parse.urlsplit(api_base_url.strip())
    if pub.netloc and api.netloc and pub.netloc != api.netloc:
        return pub.netloc
    return None


@dataclass(frozen=True)
class ZulipBotAuth:
    """Per-bot credentials loaded at runtime from host-only `0600` env files."""

    email: str
    api_key: str


@dataclass(frozen=True)
class HermesEndpoint:
    """Loopback Hermes gateway target loaded at runtime from `gateway.env`."""

    profile_id: str
    base_url: str
    api_key: str


@dataclass(frozen=True)
class ParticipantTurnResult:  # pylint: disable=too-many-instance-attributes
    """Outcome of one Hermes `/v1/runs` execution."""

    text: str
    status: str
    run_id: str | None
    usage: dict[str, Any]
    duration_ms: int
    error: str | None = None


def _basic_auth_header(email: str, api_key: str) -> str:
    encoded = base64.b64encode(f"{email}:{api_key}".encode()).decode("ascii")
    return f"Basic {encoded}"


class ZulipDiscussionClient:
    """Minimal Zulip REST client for reading topics and posting as real bots."""

    def __init__(
        self,
        api_base_url: str,
        *,
        host_header: str | None = None,
        timeout_seconds: float = DEFAULT_HTTP_TIMEOUT_SECONDS,
    ) -> None:
        self._base_url = api_base_url.rstrip("/")
        self._host_header = host_header
        self._timeout_seconds = timeout_seconds

    def _headers(self, auth: ZulipBotAuth) -> dict[str, str]:
        headers = {"Authorization": _basic_auth_header(auth.email, auth.api_key)}
        if self._host_header:
            headers["Host"] = self._host_header
        return headers

    def get_messages(
        self,
        auth: ZulipBotAuth,
        *,
        narrow: list[dict[str, str]],
        anchor: str | int = "newest",
        num_before: int = 50,
        num_after: int = 0,
    ) -> list[dict[str, Any]]:
        """Fetch messages matching a Zulip narrow filter.

        Callers use the `stream` narrow operator consistently with `send_topic_message`
        (`type: "stream"`) so queries work across all Zulip versions.
        """
        query = urllib.parse.urlencode(
            {
                "anchor": str(anchor),
                "num_before": str(num_before),
                "num_after": str(num_after),
                "narrow": json.dumps(narrow),
                "apply_markdown": "false",
            }
        )
        req = urllib.request.Request(  # noqa: S310 -- configured Zulip URL
            f"{self._base_url}/api/v1/messages?{query}",
            headers=self._headers(auth),
            method="GET",
        )
        with urllib.request.urlopen(req, timeout=self._timeout_seconds) as resp:  # noqa: S310 -- configured Zulip URL
            payload = json.loads(resp.read().decode("utf-8", errors="replace"))
        if not isinstance(payload, dict) or payload.get("result") != "success":
            raise RuntimeError(f"Zulip get_messages failed: {payload}")
        messages = payload.get("messages")
        if not isinstance(messages, list):
            return []
        return [item for item in messages if isinstance(item, dict)]

    def send_topic_message(
        self, auth: ZulipBotAuth, *, stream: str, topic: str, content: str
    ) -> int:
        """Post one stream topic message as `auth` and return its message ID."""
        data = urllib.parse.urlencode(
            {"type": "stream", "to": stream, "topic": topic, "content": content}
        ).encode("utf-8")
        headers = {
            **self._headers(auth),
            "Content-Type": "application/x-www-form-urlencoded",
        }
        req = urllib.request.Request(  # noqa: S310 -- configured Zulip URL
            f"{self._base_url}/api/v1/messages",
            data=data,
            headers=headers,
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=self._timeout_seconds) as resp:  # noqa: S310 -- configured Zulip URL
            payload = json.loads(resp.read().decode("utf-8", errors="replace"))
        if not isinstance(payload, dict) or payload.get("result") != "success":
            raise RuntimeError(f"Zulip send_topic_message failed: {payload}")
        return int(payload["id"])


class HermesRunClient:
    """Poll-based client for Hermes gateway `POST /v1/runs` executions."""

    def __init__(
        self,
        *,
        poll_interval_seconds: float = DEFAULT_POLL_INTERVAL_SECONDS,
        request_timeout_seconds: float = DEFAULT_HTTP_TIMEOUT_SECONDS,
    ) -> None:
        self._poll_interval_seconds = poll_interval_seconds
        self._request_timeout_seconds = request_timeout_seconds

    def _request_json(
        self,
        method: str,
        url: str,
        api_key: str,
        body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        headers = {"Authorization": f"Bearer {api_key}"}
        raw_body: bytes | None = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            raw_body = json.dumps(body).encode("utf-8")
        req = urllib.request.Request(url, data=raw_body, headers=headers, method=method)  # noqa: S310 -- loopback Hermes URL
        with urllib.request.urlopen(req, timeout=self._request_timeout_seconds) as resp:  # noqa: S310 -- loopback Hermes URL
            parsed = json.loads(resp.read().decode("utf-8", errors="replace"))
        if not isinstance(parsed, dict):
            raise ValueError(f"Hermes {method} {url} returned non-object JSON")
        return parsed

    def _stop_run(self, endpoint: HermesEndpoint, run_id: str) -> None:
        stop_url = (
            f"{endpoint.base_url.rstrip('/')}/v1/runs/"
            f"{urllib.parse.quote(run_id, safe='')}/stop"
        )
        try:
            self._request_json("POST", stop_url, endpoint.api_key, {})
        except (urllib.error.URLError, OSError, ValueError):
            return

    def run_turn(
        self,
        endpoint: HermesEndpoint,
        *,
        prompt: str,
        instructions: str,
        session_id: str,
        timeout_seconds: int,
    ) -> ParticipantTurnResult:
        """Start one Hermes run and poll until terminal status or timeout."""
        started = time.monotonic()
        deadline = started + max(1, timeout_seconds)
        base = endpoint.base_url.rstrip("/")
        run_id: str | None = None
        try:
            created = self._request_json(
                "POST",
                f"{base}/v1/runs",
                endpoint.api_key,
                {
                    "input": prompt,
                    "instructions": instructions,
                    "session_id": session_id,
                },
            )
            run_id = str(
                created.get("run_id") or created.get("runId") or created.get("id") or ""
            ).strip()
            if not run_id:
                raise ValueError("Hermes POST /v1/runs response missing run_id")
            status_url = f"{base}/v1/runs/{urllib.parse.quote(run_id, safe='')}"
            current = created
            while str(current.get("status", "")).lower() not in TERMINAL_RUN_STATUSES:
                if time.monotonic() >= deadline:
                    self._stop_run(endpoint, run_id)
                    return ParticipantTurnResult(
                        text="",
                        status="timed_out",
                        run_id=run_id,
                        usage={},
                        duration_ms=int((time.monotonic() - started) * 1000),
                        error=f"timed out after {timeout_seconds}s",
                    )
                time.sleep(self._poll_interval_seconds)
                current = self._request_json("GET", status_url, endpoint.api_key)
            status = str(current.get("status", "failed")).lower()
            output = current.get("output")
            text = output.strip() if isinstance(output, str) else ""
            usage = (
                dict(current["usage"]) if isinstance(current.get("usage"), dict) else {}
            )
            error = str(current["error"]) if current.get("error") is not None else None
            return ParticipantTurnResult(
                text=text,
                status=status,
                run_id=run_id,
                usage=usage,
                duration_ms=int((time.monotonic() - started) * 1000),
                error=error,
            )
        except (urllib.error.URLError, OSError, TimeoutError, ValueError) as exc:
            return ParticipantTurnResult(
                text="",
                status="failed",
                run_id=run_id,
                usage={},
                duration_ms=int((time.monotonic() - started) * 1000),
                error=str(exc),
            )


class PaperclipCrossPoster:
    """Post final roundtable syntheses onto a linked Paperclip issue."""

    def __init__(
        self,
        *,
        api_url: str,
        public_url: str,
        company_id: str,
        email: str,
        password: str,
    ) -> None:
        self._api_url = api_url.rstrip("/")
        self._public_url = public_url.rstrip("/")
        self._company_id = company_id
        self._email = email
        self._password = password

    def _resolve_issue(self, call: Any, issue_ref: str) -> tuple[str, str]:
        ref = issue_ref.strip()
        if not ref:
            raise ValueError("Paperclip issue reference must not be empty")
        issues = call(
            f"/api/companies/{urllib.parse.quote(self._company_id, safe='')}/issues"
        )
        if isinstance(issues, list):
            ref_lower = ref.lower()
            for row in issues:
                if not isinstance(row, dict):
                    continue
                row_company = row.get("companyId")
                if row_company is not None and str(row_company) != self._company_id:
                    continue
                issue_id = str(row.get("id") or "").strip()
                if not issue_id:
                    continue
                identifier = str(row.get("identifier") or "").strip()
                candidates = {issue_id.lower()}
                if identifier:
                    candidates.add(identifier.lower())
                if ref_lower in candidates:
                    return issue_id, identifier or issue_id
        raise ValueError(
            f"Paperclip issue {ref!r} was not found in company {self._company_id!r}"
        )

    def post_synthesis(self, issue_ref: str, body: str) -> str:
        """Create a comment on `issue_ref` and return its display URL."""
        call = paperclip_owner(
            self._api_url,
            self._email,
            self._password,
            public_origin=self._public_url,
        )
        issue_id, identifier = self._resolve_issue(call, issue_ref)
        call(
            f"/api/issues/{urllib.parse.quote(issue_id, safe='')}/comments",
            {"body": body},
        )
        if "-" in identifier and len(identifier) < 20:
            return f"{self._public_url}/issues/{identifier}"
        return f"{self._public_url}/issues/{issue_id}"
