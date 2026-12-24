"""Paperclip API client and session helpers built on `JsonClient`.

Paperclip lists aren't paged the way Forgejo's are, so this has no `paginate`.
"""

import os
import time
from collections.abc import Callable, Mapping
from http import HTTPStatus
from typing import Any

from control_plane.clients.http import ClientError, JsonClient

Call = Callable[..., Any]

# Better Auth rate-limits POST /api/auth/sign-in/email to 3 requests per 10s.
# Three attempts cover short bursts while capping any server-supplied wait.
SIGN_IN_RATE_LIMIT_MAX_ATTEMPTS = 3
SIGN_IN_RATE_LIMIT_DEFAULT_WAIT_SECONDS = 11.0
SIGN_IN_RATE_LIMIT_MAX_WAIT_SECONDS = 15.0


def sign_in_retry_delay(headers: Mapping[str, str] | None) -> float:
    """Return bounded seconds to wait before retrying a rate-limited sign-in."""
    if headers:
        lowered = {key.lower(): value for key, value in headers.items()}
        for name in ("retry-after", "x-retry-after"):
            raw = lowered.get(name, "").strip()
            if not raw:
                continue
            try:
                seconds = float(raw)
            except ValueError:
                continue
            if seconds >= 0:
                return min(seconds, SIGN_IN_RATE_LIMIT_MAX_WAIT_SECONDS)
    return SIGN_IN_RATE_LIMIT_DEFAULT_WAIT_SECONDS


class PaperclipClient(JsonClient):
    """Bearer-authenticated Paperclip JSON client."""

    def __init__(self, origin: str, token: str, **options: Any) -> None:
        super().__init__(origin, auth_header="Bearer " + token, **options)


class _OwnerCaller:
    """Callable credential wrapper with an explicit authorization class."""

    def __init__(self, call: Call, *, owner: bool) -> None:
        self.call = call
        self.board_owner = owner

    def __call__(
        self, path: str, body: Any = None, method: str | None = None, **kwargs: Any
    ) -> Any:
        return self.call(path, body, method, **kwargs)


def paperclip_owner(
    origin: str, email: str, password: str, *, timeout: float = 15
) -> Call:
    """Return a Paperclip caller signed in with the board-owner cookie session.

    Paperclip requires an active heartbeat run ID (`X-Paperclip-Run-Id`) for
    agent API keys writing across issues. Host and sandbox systemd timers run
    outside a heartbeat run, so they authenticate with the board-owner session
    instead.
    """
    base = origin.rstrip("/")
    client = JsonClient(
        base,
        headers={"Origin": base},
        timeout=timeout,
        cookies=True,
    )
    payload = {"email": email, "password": password}
    for attempt in range(SIGN_IN_RATE_LIMIT_MAX_ATTEMPTS):
        response = client.request("POST", "/api/auth/sign-in/email", payload)
        if HTTPStatus.OK <= response.status < HTTPStatus.MULTIPLE_CHOICES:
            return _OwnerCaller(client.call, owner=True)
        if (
            response.status == HTTPStatus.TOO_MANY_REQUESTS
            and attempt + 1 < SIGN_IN_RATE_LIMIT_MAX_ATTEMPTS
        ):
            time.sleep(sign_in_retry_delay(response.headers))
            continue
        raise ClientError("POST", "/api/auth/sign-in/email", response.status)
    return _OwnerCaller(client.call, owner=False)


def paperclip_from_env(*, timeout: float = 15) -> Call:
    """Build a Paperclip caller from environment credentials."""
    origin = os.environ["PAPERCLIP_API_URL"]
    email = os.environ.get("PAPERCLIP_OWNER_EMAIL", "").strip()
    password = os.environ.get("PAPERCLIP_OWNER_PASSWORD", "").strip()
    if email and password:
        caller = paperclip_owner(origin, email, password, timeout=timeout)
        return _OwnerCaller(caller, owner=getattr(caller, "board_owner", False) is True)
    run_id = os.environ.get("PAPERCLIP_RUN_ID", "").strip()
    headers = {"X-Paperclip-Run-Id": run_id} if run_id else None
    client = PaperclipClient(
        origin, os.environ["PAPERCLIP_API_KEY"], headers=headers, timeout=timeout
    )
    return _OwnerCaller(client.call, owner=False)
