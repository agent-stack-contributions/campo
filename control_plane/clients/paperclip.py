"""Paperclip API client and session helpers built on `JsonClient`.

Paperclip lists aren't paged the way Forgejo's are, so this has no `paginate`.
"""

import http.cookiejar
import os
import time
from collections.abc import Callable, Mapping
from http import HTTPStatus
from typing import Any
from urllib.parse import urlsplit

from control_plane.clients.http import ClientError, JsonClient

Call = Callable[..., Any]
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})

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


def _origin_header(url: str) -> str:
    parsed = urlsplit(url.strip())
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError("Expected an http or https origin.")
    return f"{parsed.scheme}://{parsed.netloc}"


class _LoopbackSecureCookiePolicy(http.cookiejar.DefaultCookiePolicy):
    """Allow returning `Secure` session cookies only to the pinned loopback host.

    When Paperclip runs behind an external HTTPS reverse proxy
    (`PAPERCLIP_AUTH_PUBLIC_BASE_URL=https://...`), Better Auth enforces an
    `Origin` header matching that public HTTPS origin and marks session cookies
    `Secure`. Python's `DefaultCookiePolicy` otherwise refuses to send those
    cookies back over `http://127.0.0.1:<port>` even though loopback is a local
    trustworthy context (RFC 6265 / W3C Secure Contexts).
    """

    def __init__(self, loopback_host: str) -> None:
        super().__init__()
        self._loopback_host = loopback_host

    def return_ok_secure(self, cookie: Any, request: Any) -> bool:
        if (
            request.type == "http"
            and urlsplit(request.full_url).hostname == self._loopback_host
        ):
            return True
        return super().return_ok_secure(cookie, request)


def paperclip_owner(
    origin: str,
    email: str,
    password: str,
    *,
    public_origin: str | None = None,
    timeout: float = 15,
) -> Call:
    """Return a Paperclip caller signed in with the board-owner cookie session.

    Paperclip requires an active heartbeat run ID (`X-Paperclip-Run-Id`) for
    agent API keys writing across issues. Host and sandbox systemd timers run
    outside a heartbeat run, so they authenticate with the board-owner session
    instead.
    """
    base = origin.rstrip("/")
    parsed_base = urlsplit(base)
    header_origin = (
        _origin_header(public_origin) if public_origin else _origin_header(base)
    )
    cookie_policy: http.cookiejar.CookiePolicy | None = None
    if (
        parsed_base.scheme == "http"
        and parsed_base.hostname in _LOOPBACK_HOSTS
        and header_origin.startswith("https://")
    ):
        cookie_policy = _LoopbackSecureCookiePolicy(parsed_base.hostname)
    client = JsonClient(
        base,
        headers={"Origin": header_origin},
        timeout=timeout,
        cookies=True,
        cookie_policy=cookie_policy,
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
    parts = urlsplit(os.environ["PAPERCLIP_API_URL"])
    path = parts.path.rstrip("/").removesuffix("/api")
    origin = parts._replace(path=path).geturl()
    email = os.environ.get("PAPERCLIP_OWNER_EMAIL", "").strip()
    password = os.environ.get("PAPERCLIP_OWNER_PASSWORD", "").strip()
    if email and password:
        public_origin = os.environ.get("PAPERCLIP_PUBLIC_URL", "").strip() or None
        caller = paperclip_owner(
            origin, email, password, public_origin=public_origin, timeout=timeout
        )
        return _OwnerCaller(caller, owner=getattr(caller, "board_owner", False) is True)
    run_id = os.environ.get("PAPERCLIP_RUN_ID", "").strip()
    headers = {"X-Paperclip-Run-Id": run_id} if run_id else None
    client = PaperclipClient(
        origin, os.environ["PAPERCLIP_API_KEY"], headers=headers, timeout=timeout
    )
    return _OwnerCaller(client.call, owner=False)
