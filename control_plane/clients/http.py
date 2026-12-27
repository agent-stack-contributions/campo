"""One JSON-over-HTTP client for a single trusted origin.

Stdlib only. It uses no proxy, refuses every redirect so a credential never leaves
the origin, and allows only the http and https schemes. Errors name the method, the
path without its query and the status, never a body or a header.
"""

import http.cookiejar
import json
import ssl
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import (
    HTTPCookieProcessor,
    HTTPRedirectHandler,
    HTTPSHandler,
    ProxyHandler,
    Request,
    build_opener,
)


class PageCapExceeded(RuntimeError):
    """The listing needed more pages than `max_pages`. Nothing is returned."""


class ClientError(RuntimeError):
    """A request that failed or returned an error status. Carries no body."""

    def __init__(self, method: str, path: str, status: int | None = None) -> None:
        self.method = method
        self.path = path.split("?", 1)[0]
        self.status = status
        outcome = "failed" if status is None else f"returned HTTP {status}"
        super().__init__(f"{method} {self.path} {outcome}")


@dataclass(frozen=True)
class Response:
    """The status, the parsed JSON body (None when empty or not JSON) and headers."""

    status: int
    data: Any
    headers: Mapping[str, str] = field(default_factory=dict)


class NoRedirect(HTTPRedirectHandler):
    """Stop urllib from following 3xx redirects with stored credentials or cookies."""

    def redirect_request(  # noqa: PLR0913 -- urllib override
        self, req: Request, fp: Any, code: int, msg: str, headers: Any, newurl: str
    ) -> None:
        # Returning None makes urllib raise the 3xx as an HTTPError.
        return None


class JsonClient:
    """Calls one origin. `auth_header` is the full Authorization header value."""

    def __init__(  # noqa: PLR0913 -- every option is a keyword with a default
        self,
        origin: str,
        *,
        auth_header: str | None = None,
        headers: Mapping[str, str] | None = None,
        timeout: float = 15,
        cafile: str | None = None,
        cookies: bool = False,
        cookie_policy: http.cookiejar.CookiePolicy | None = None,
    ) -> None:
        if urlsplit(origin).scheme not in ("http", "https"):
            raise ValueError("Expected an http or https origin.")
        self.origin = origin.rstrip("/")
        # Credential wrappers in paperclip.py explicitly mark owner sessions.
        # A directly constructed JSON client therefore fails closed for Board-
        # only recovery operations.
        self.board_owner = False
        self.timeout = timeout
        self.headers = {"Content-Type": "application/json", **(headers or {})}
        if auth_header:
            self.headers["Authorization"] = auth_header
        handlers: list[Any] = [ProxyHandler({}), NoRedirect()]
        if cookies:
            handlers.append(
                HTTPCookieProcessor(http.cookiejar.CookieJar(policy=cookie_policy))
            )
        if cafile:
            handlers.append(
                HTTPSHandler(context=ssl.create_default_context(cafile=cafile))
            )
        self.opener = build_opener(*handlers)

    def request(self, method: str, path: str, body: Any = None) -> Response:
        """Return the response for any HTTP status, a 3xx included.

        A transport failure raises ClientError. Use `call` to raise on a bad status.
        """
        if not path.startswith("/") or path.startswith("//"):
            raise ValueError("Expected a path that starts with a single slash.")
        request = Request(  # noqa: S310 -- scheme checked in __init__
            self.origin + path,
            method=method,
            headers=self.headers,
            data=None if body is None else json.dumps(body).encode(),
        )
        try:
            with self.opener.open(request, timeout=self.timeout) as response:
                return _read(response.status, response.read(), response.headers)
        except HTTPError as error:
            try:
                return _read(error.code, error.read(), error.headers)
            finally:
                error.close()
        except (OSError, ValueError) as error:
            raise ClientError(method, path) from error

    def call(self, path: str, body: Any = None, method: str | None = None) -> Any:
        """Return the parsed body, or raise ClientError on a non-2xx status."""
        verb = method or ("GET" if body is None else "POST")
        response = self.request(verb, path, body)
        if not 200 <= response.status < 300:
            raise ClientError(verb, path, response.status)
        return response.data


def _read(status: int, raw: bytes, headers: Any) -> Response:
    try:
        data = json.loads(raw) if raw else None
    except ValueError:
        data = None
    return Response(
        status, data, {key.lower(): value for key, value in headers.items()}
    )
