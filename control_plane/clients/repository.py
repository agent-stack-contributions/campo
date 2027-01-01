"""Bounded repository GET requests. Never return host diagnostics to the caller."""

import json
from concurrent.futures import Future
from http.client import HTTPException
from threading import BoundedSemaphore, Thread
from time import monotonic
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request

from control_plane.clients.http import JsonClient

# Leave room for base64 and line wrapping around one 4 MiB image.
MAX_RESPONSE = 6 * 1024 * 1024
SECONDS = 20
MAX_REQUESTS = 40
_SLOTS = BoundedSemaphore(4)


class ReadError(Exception):
    """Only fixed diagnostics, never exception text from the network."""


class Missing(ReadError):
    def __init__(self) -> None:
        super().__init__("HTTP 404: repository or object unavailable")


def _status(code: int) -> ReadError:
    if code == 404:
        return Missing()
    if 300 <= code < 400:
        return ReadError("Redirect refused")
    if 500 <= code < 600:
        return ReadError("HTTP 5xx: repository service failed")
    return ReadError(
        {
            401: "HTTP 401: authentication failed",
            403: "HTTP 403: access denied",
            429: "HTTP 429: rate limited",
        }.get(code, "Unexpected repository status")
    )


class RepositoryGet:
    """One budget for all requests in a tool call, with no automatic retries."""

    def __init__(self, client: JsonClient, base: str) -> None:
        self.client = client
        self.base = base
        self.deadline = monotonic() + SECONDS
        self.remaining = MAX_REQUESTS

    def _time(self) -> float:
        left = self.deadline - monotonic()
        if left <= 0:
            raise ReadError("Repository timeout")
        return left

    def _fetch(self, request: Request, result: Future[bytes]) -> None:
        try:
            # JsonClient.request reads the entire body, including error pages.
            with self.client.opener.open(
                request, timeout=min(5, self._time())
            ) as response:
                if response.status != 200:
                    raise _status(response.status)
                data = bytearray()
                while len(data) <= MAX_RESPONSE:
                    self._time()
                    chunk = response.read1(min(65536, MAX_RESPONSE + 1 - len(data)))
                    if not chunk:
                        if response.length:
                            raise ReadError("Incomplete repository response")
                        result.set_result(bytes(data))
                        return
                    data.extend(chunk)
                raise ReadError("Repository response exceeds limit")
        except HTTPError as exc:
            exc.close()
            result.set_exception(_status(exc.code))
        except ReadError as exc:
            result.set_exception(exc)
        except (OSError, HTTPException, ValueError) as exc:
            reason = exc.reason if isinstance(exc, URLError) else exc
            result.set_exception(
                ReadError(
                    "Repository timeout"
                    if isinstance(reason, TimeoutError)
                    else "Repository connection failed"
                )
            )
        finally:
            _SLOTS.release()

    def get(self, suffix: str = "") -> Any:
        self._time()
        if not self.remaining:
            raise ReadError("Repository request limit reached")
        self.remaining -= 1
        request = Request(  # noqa: S310 -- JsonClient checks the scheme
            self.client.origin + self.base + suffix,
            headers=self.client.headers,
            method="GET",
        )
        # Socket timeouts alone cannot bound DNS or a slow stream of headers.
        # Cap lingering workers as well as how long the caller waits.
        if not _SLOTS.acquire(blocking=False):
            raise ReadError("Repository reader busy")
        result: Future[bytes] = Future()
        Thread(target=self._fetch, args=(request, result), daemon=True).start()
        try:
            value = json.loads(result.result(timeout=self._time()).decode("utf-8"))
        except TimeoutError:
            raise ReadError("Repository timeout") from None
        except (ValueError, RecursionError):
            raise ReadError("Invalid repository response") from None
        self._time()
        return value
