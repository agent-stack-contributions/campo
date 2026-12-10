"""Paperclip HTTP authentication helpers for review-wake and merge timers."""

import json
import os
from collections.abc import Callable
from http.cookiejar import CookieJar
from typing import Any
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import (
    HTTPCookieProcessor,
    HTTPRedirectHandler,
    ProxyHandler,
    Request,
    build_opener,
)

Call = Callable[..., Any]


class _NoRedirect(HTTPRedirectHandler):
    """Reject redirects so credentials never cross to another host."""

    def redirect_request(  # noqa: PLR0913 -- standard library hook signature
        self,
        req: Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> Request | None:
        raise HTTPError(req.full_url, code, msg, headers, fp)


def http(origin: str, header: str, extra: dict[str, str] | None = None) -> Call:
    """A JSON caller for one trusted origin. It never follows a redirect."""
    if urlsplit(origin).scheme not in ("http", "https"):
        raise ValueError("Expected an http or https origin.")
    opener = build_opener(ProxyHandler({}), _NoRedirect())

    def call(
        path: str, body: dict[str, Any] | None = None, method: str | None = None
    ) -> Any:
        request = Request(  # noqa: S310 -- scheme checked above
            origin.rstrip("/") + path,
            data=None if body is None else json.dumps(body).encode(),
            headers={
                "Authorization": header,
                "Content-Type": "application/json",
                **(extra or {}),
            },
            method=method,
        )
        try:
            with opener.open(request, timeout=15) as response:
                payload = response.read()
                return json.loads(payload) if payload else None
        except HTTPError as error:
            raise RuntimeError(
                f"{method or 'GET'} {path} returned HTTP {error.code}"
            ) from None
        except (OSError, ValueError) as error:
            raise RuntimeError(f"{method or 'GET'} {path} failed: {error}") from None

    return call


def paperclip_owner(origin: str, email: str, password: str) -> Call:
    """A JSON caller signed into Paperclip as the sandbox board owner.

    Paperclip requires an active heartbeat run ID (`X-Paperclip-Run-Id`) for
    agent API keys writing across issues (`cross_issue_influence_run_context_required`).
    Host systemd timers run outside any Paperclip heartbeat run, so they
    authenticate with the sandbox's board-owner session instead.
    """
    if urlsplit(origin).scheme not in ("http", "https"):
        raise ValueError("Expected an http or https origin.")
    base = origin.rstrip("/")
    opener = build_opener(
        ProxyHandler({}),
        HTTPCookieProcessor(CookieJar()),
        _NoRedirect(),
    )

    def call(
        path: str, body: dict[str, Any] | None = None, method: str | None = None
    ) -> Any:
        request = Request(  # noqa: S310 -- scheme checked above
            base + path,
            data=None if body is None else json.dumps(body).encode(),
            headers={
                "Content-Type": "application/json",
                "Origin": base,
            },
            method=method,
        )
        try:
            with opener.open(request, timeout=15) as response:
                payload = response.read()
                return json.loads(payload) if payload else None
        except HTTPError as error:
            raise RuntimeError(
                f"{method or 'GET'} {path} returned HTTP {error.code}"
            ) from None
        except (OSError, ValueError) as error:
            raise RuntimeError(f"{method or 'GET'} {path} failed: {error}") from None

    call("/api/auth/sign-in/email", {"email": email, "password": password})
    return call


def paperclip_from_env() -> Call:
    """Build a Paperclip client from environment credentials."""
    origin = os.environ["PAPERCLIP_API_URL"]
    email = os.environ.get("PAPERCLIP_OWNER_EMAIL", "").strip()
    password = os.environ.get("PAPERCLIP_OWNER_PASSWORD", "").strip()
    if email and password:
        return paperclip_owner(origin, email, password)
    return http(
        origin,
        "Bearer " + os.environ["PAPERCLIP_API_KEY"],
        {"X-Paperclip-Run-Id": os.environ.get("PAPERCLIP_RUN_ID", "")},
    )
